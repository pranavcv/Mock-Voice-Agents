"""Fake OpenAI-compatible STT / LLM / TTS for nva.

    loadlab providers --corpus corpus-data --profiles profiles/providers.yaml --port 8766

Configure each nva stage in the backend as provider `openai` with `baseUrl` = `http://<host>:8766/v1` and any
non-empty API key (nva requires one; it is never checked here). Only the OpenAI adapters forward `baseUrl` today,
see docs/GAPS.md.

Every request draws its latency from the model's profile and may get an injected fault (`error_p`: an HTTP error;
`slow_p`: extra delay before the first byte, which can exceed nva's 5 s read timeout on purpose).
"""

from __future__ import annotations

import asyncio
import logging
import random
import time
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

from aiohttp import web

from loadlab.corpus import MP3_KEY, MP3_RATE, Corpus, Role, pcm_key
from loadlab.metrics import PROV_FAULTS, PROV_INFLIGHT, PROV_REQUESTS, PROV_RESPONSE, add_common_routes
from loadlab.providers import llm, responses, speech
from loadlab.providers.profiles import ClientGone, ProviderBook, ProviderProfile
from loadlab.runtime import new_loop

log = logging.getLogger("loadlab.providers")

CORPUS = web.AppKey("corpus", Corpus)
BOOK = web.AppKey("book", ProviderBook)

Handler = Callable[[ProviderProfile, random.Random], Awaitable[web.StreamResponse]]


def _error(status: int, message: str) -> web.Response:
    return web.json_response(
        {"error": {"message": message, "type": "loadlab_fault", "code": status}}, status=status
    )


async def _run(
    endpoint: str, profile: ProviderProfile, rng: random.Random, handler: Handler
) -> web.StreamResponse:
    """Faults, metrics and the in-flight gauge around one fake request."""
    gauge = PROV_INFLIGHT.labels(endpoint)
    gauge.inc()
    started = time.perf_counter()
    status: int | str = 500
    try:
        if profile.error_p and rng.random() < profile.error_p:
            status = rng.choice(profile.error_statuses)
            PROV_FAULTS.labels(endpoint, f"http_{status}").inc()
            await asyncio.sleep(rng.uniform(0.05, 0.3))
            return _error(status, "loadlab injected fault")
        if profile.slow_p and rng.random() < profile.slow_p:
            PROV_FAULTS.labels(endpoint, "slow").inc()
            await asyncio.sleep(profile.slow_extra.sample_s(rng))
        try:
            response = await handler(profile, rng)
        except ClientGone as gone:
            status = "client_closed"
            return gone.response
        except asyncio.CancelledError:
            # aiohttp cancels the handler when the client disconnects mid-response: same thing, seen earlier.
            status = "client_closed"
            raise
        status = response.status
        return response
    finally:
        gauge.dec()
        PROV_REQUESTS.labels(endpoint, profile.name, str(status)).inc()
        PROV_RESPONSE.labels(endpoint, profile.name).observe(time.perf_counter() - started)


async def _json(request: web.Request) -> dict[str, Any] | None:
    try:
        body = await request.json()
    except ValueError:
        return None
    return body if isinstance(body, dict) else None


async def chat_completions(request: web.Request) -> web.StreamResponse:
    body = await _json(request)
    if body is None:
        return _error(400, "body must be a JSON object")
    profile = request.app[BOOK].for_model(body.get("model"))
    corpus = request.app[CORPUS]
    return await _run(
        "llm", profile, llm.request_rng(body), lambda p, _: llm.complete(request, body, p, corpus)
    )


async def responses_api(request: web.Request) -> web.StreamResponse:
    body = await _json(request)
    if body is None:
        return _error(400, "body must be a JSON object")
    profile = request.app[BOOK].for_model(body.get("model"))
    corpus = request.app[CORPUS]
    return await _run(
        "responses",
        profile,
        llm.request_rng(body),
        lambda p, rng: responses.responses(request, body, p, corpus, rng),
    )


async def unknown_route(request: web.Request) -> web.Response:
    """Log anything a client calls that loadlab does not fake, so a missing endpoint is obvious."""
    log.warning("no fake for %s %s", request.method, request.path)
    PROV_REQUESTS.labels("unknown", "-", "404").inc()
    return _error(404, f"loadlab does not fake {request.method} {request.path}")


async def audio_speech(request: web.Request) -> web.StreamResponse:
    body = await _json(request)
    if body is None:
        return _error(400, "body must be a JSON object")
    profile = request.app[BOOK].for_model(body.get("model"))
    corpus = request.app[CORPUS]
    return await _run(
        "tts", profile, random.Random(), lambda p, rng: speech.speech(request, body, p, corpus, rng)
    )


async def audio_transcriptions(request: web.Request) -> web.StreamResponse:
    form = await request.post()
    profile = request.app[BOOK].for_model(form.get("model"))
    corpus = request.app[CORPUS]
    return await _run(
        "stt", profile, random.Random(), lambda p, rng: speech.transcriptions(request, p, corpus, rng, form)
    )


async def models(request: web.Request) -> web.Response:
    book = request.app[BOOK]
    names = sorted({*book.models, *book.profiles})
    return web.json_response(
        {"object": "list", "data": [{"id": n, "object": "model", "owned_by": "loadlab"} for n in names]}
    )


def build_app(corpus: Corpus, book: ProviderBook) -> web.Application:
    # Uploads for STT are a few seconds of 16-bit audio; 25 MB is OpenAI's own limit.
    app = web.Application(client_max_size=25 * 1024 * 1024)
    app[CORPUS] = corpus
    app[BOOK] = book
    add_common_routes(app, "providers")
    for prefix in ("/v1", ""):
        app.router.add_post(f"{prefix}/chat/completions", chat_completions)
        app.router.add_post(f"{prefix}/responses", responses_api)
        app.router.add_post(f"{prefix}/audio/speech", audio_speech)
        app.router.add_post(f"{prefix}/audio/transcriptions", audio_transcriptions)
        app.router.add_get(f"{prefix}/models", models)
    app.router.add_route("*", "/{tail:.*}", unknown_route)
    return app


def load_corpus(root: Path) -> Corpus:
    return Corpus.load(root, {Role.PERSONA: [MP3_KEY, pcm_key(MP3_RATE)], Role.AUT: []})


def serve(corpus_dir: Path, profiles_path: Path | None, host: str, port: int) -> None:
    book = ProviderBook.from_yaml(profiles_path) if profiles_path else ProviderBook({})
    app = build_app(load_corpus(corpus_dir), book)
    web.run_app(app, host=host, port=port, print=None, access_log=None, loop=new_loop())
