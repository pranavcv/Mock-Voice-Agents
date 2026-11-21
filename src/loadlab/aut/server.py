"""The mock agent-under-test server: the bridge's custom websocket connector dials this.

    loadlab aut --corpus corpus-data --profiles profiles/aut.yaml --port 8765 --records out/aut-calls.jsonl

Any path upgrades to a websocket. If LOADLAB_AUT_TOKEN is set, the handshake must carry `Authorization: Bearer
<token>` (the bridge sends the AUT's configured auth token this way); the token is compared, never logged.
"""

from __future__ import annotations

import asyncio
import hmac
import json
import logging
import os
import random
import time
import uuid
from pathlib import Path
from typing import IO

from aiohttp import web

from loadlab.aut.call import AutCall, CallRecord
from loadlab.aut.capture import UplinkCapture
from loadlab.aut.profiles import ProfileBook, ProfileError
from loadlab.corpus import Corpus, Role, pcm_key
from loadlab.metrics import AUT_ACTIVE, AUT_CALLS, AUT_HANDSHAKES, add_common_routes
from loadlab.runtime import new_loop

log = logging.getLogger("loadlab.aut")

RATES = (8000, 16000, 24000, 48000)
CORPUS = web.AppKey("corpus", Corpus)
PROFILES = web.AppKey("profiles", ProfileBook)
TOKEN = web.AppKey("token", str)


class RecordSink:
    """Appends one JSON line per finished call."""

    def __init__(self, path: Path | None) -> None:
        self._file: IO[str] | None = None
        if path is not None:
            path.parent.mkdir(parents=True, exist_ok=True)
            self._file = path.open("a", encoding="utf-8")

    def write(self, record: CallRecord) -> None:
        if self._file is not None:
            self._file.write(json.dumps(record.to_json(), separators=(",", ":")) + "\n")
            self._file.flush()

    def close(self) -> None:
        if self._file is not None:
            self._file.close()


RECORDS = web.AppKey("records", RecordSink)
SAVE_AUDIO = web.AppKey("save_audio", Path)


def _authorized(request: web.Request, token: str) -> bool:
    if not token:
        return True
    header = request.headers.get("Authorization", "")
    scheme, _, value = header.partition(" ")
    return scheme.lower() == "bearer" and hmac.compare_digest(value.encode(), token.encode())


async def handle(request: web.Request) -> web.StreamResponse:
    app = request.app
    if not _authorized(request, app[TOKEN]):
        AUT_HANDSHAKES.labels("unauthorized").inc()
        return web.Response(status=401, text="unauthorized")
    try:
        profile, seed = app[PROFILES].resolve(request.query)
    except ProfileError as exc:
        AUT_HANDSHAKES.labels("bad_profile").inc()
        log.warning("rejecting handshake: %s", exc)
        return web.Response(status=400, text=str(exc))

    if profile.sample_rate not in RATES:
        AUT_HANDSHAKES.labels("bad_profile").inc()
        return web.Response(
            status=400, text=f"sr must be one of {RATES} (the corpus is pre-rendered at those)"
        )

    seed = seed if seed is not None else random.SystemRandom().getrandbits(31)
    rng = random.Random(seed)
    chaos = profile.chaos
    if chaos.handshake_503 and rng.random() < chaos.handshake_503:
        AUT_HANDSHAKES.labels("chaos_503").inc()
        return web.Response(status=503, text="loadlab chaos: unavailable")
    if chaos.slow_accept and rng.random() < chaos.slow_accept:
        AUT_HANDSHAKES.labels("chaos_slow").inc()
        await asyncio.sleep(chaos.slow_accept_s)

    ws = web.WebSocketResponse(max_msg_size=4 * 1024 * 1024, autoping=True)
    await ws.prepare(request)
    AUT_HANDSHAKES.labels("ok").inc()
    record = CallRecord(
        session_id=f"loadlab-{uuid.uuid4().hex[:16]}",
        profile=profile.name,
        seed=seed,
        remote=request.remote,
        sample_rate=profile.sample_rate,
    )

    def abort() -> None:
        if request.transport is not None:
            request.transport.abort()

    gauge = AUT_ACTIVE.labels(profile.name)
    gauge.inc()
    capture = None
    save_dir = app.get(SAVE_AUDIO)
    if save_dir is not None:
        capture = UplinkCapture(save_dir, record.session_id, profile.sample_rate, time.monotonic())
    try:
        await AutCall(ws, profile, app[CORPUS], record, abort=abort, capture=capture).run()
    finally:
        gauge.dec()
        AUT_CALLS.labels(profile.name, record.end).inc()
        app[RECORDS].write(record)
        log.info(
            "call %s ended=%s turns=%d interruptions=%d latency_ms=%s",
            record.session_id,
            record.end,
            record.bot_turns,
            record.interruptions,
            record.persona_latency_ms[:3],
        )
    return ws


def build_app(
    corpus: Corpus, profiles: ProfileBook, records: RecordSink, token: str, save_audio: Path | None = None
) -> web.Application:
    app = web.Application()
    if save_audio is not None:
        app[SAVE_AUDIO] = save_audio
    app[CORPUS] = corpus
    app[PROFILES] = profiles
    app[RECORDS] = records
    app[TOKEN] = token
    add_common_routes(app, "aut")

    async def _close(app: web.Application) -> None:
        app[RECORDS].close()

    app.on_cleanup.append(_close)
    app.router.add_get("/{tail:.*}", handle)
    return app


def load_corpus(root: Path, profiles: ProfileBook) -> Corpus:
    missing = sorted({p.sample_rate for p in profiles.profiles.values()} - set(RATES))
    if missing:
        # The corpus is pre-rendered at RATES only; another rate would need resampling per call.
        raise ProfileError(f"profile sample rates {missing} are not pre-rendered; use one of {RATES}")
    # Every rate is loaded: a query string (`sr=`) can pick any of them per call.
    return Corpus.load(root, {Role.AUT: [pcm_key(r) for r in RATES], Role.PERSONA: []})


def serve(
    corpus_dir: Path,
    profiles_path: Path | None,
    host: str,
    port: int,
    records: Path | None,
    save_audio: Path | None = None,
) -> None:
    profiles = ProfileBook.from_yaml(profiles_path) if profiles_path else ProfileBook({})
    corpus = load_corpus(corpus_dir, profiles)
    log.info(
        "mock AUT on %s:%d with %d aut clips, profiles %s",
        host,
        port,
        len(corpus.clips(Role.AUT)),
        sorted(profiles.profiles),
    )
    if save_audio is not None:
        log.info("saving received persona audio to %s", save_audio)
    app = build_app(
        corpus, profiles, RecordSink(records), os.environ.get("LOADLAB_AUT_TOKEN", ""), save_audio
    )
    web.run_app(app, host=host, port=port, print=None, access_log=None, loop=new_loop())
