"""The load driver: keep N calls in flight, step N up, record what every call did.

    loadlab drive --aut-url wss://loadlab.example/ws?profile=realistic --provider-url http://loadlab:8766/v1 \\
        --steps 1,5,10,20,40 --hold 600 --out out/ramp-1

Closed loop: within a step, a new call starts whenever one finishes, so concurrency stays at the step's target (new
calls are spaced by `--launch-rate` to avoid a thundering herd). `--spike N --spike-window 30` instead goes 0 -> N
inside the window: cold starts and `NUM_IDLE_PROCESSES` sizing.

`--system single` drives the single service instead: one `POST /simulations` per call to `--worker-url`, the report
and the audio stream back to the sink (`--callback-base` is how the worker reaches it). A 503 (at capacity) is recorded
as `rejected`, never retried in place.

A call is finished when nva's report reaches the sink; when its room is gone and no agent ever joined (`not_served`:
LiveKit never handed the dispatch to a worker; needs the webhook); when its room is gone and no report arrived within a
grace period (`no_report`); or at a hard timeout (the room is then deleted). One `list_rooms` call per poll covers every active room.

Writes `<out>/calls.jsonl` as calls finish (safe to tail and to kill), and `calls.csv` plus `summary.json` at the end.
Each step boundary becomes a Grafana annotation when `--grafana-url` and GRAFANA_TOKEN are set.
"""

from __future__ import annotations

import asyncio
import contextlib
import csv
import dataclasses
import json
import logging
import os
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

import aiohttp
import redis.asyncio
from aiohttp import web
from livekit import api

from loadlab.driver.backend import (
    ROOM_PREFIX,
    CallSpec,
    Dispatched,
    Rejected,
    dispatch_call,
    dispatch_single,
    new_run_id,
)
from loadlab.driver.sink import Sink, build_app
from loadlab.driver.summary import summarize

log = logging.getLogger("loadlab.drive")

POLL_S = 5.0
NO_REPORT_GRACE_S = 45.0  # nva retries its report for 30 s after leaving


@dataclass
class CallRow:
    run_id: str
    step: int
    target: int
    launched_at: float
    outcome: str = "running"  # report | no_report | not_served | timeout | dispatch_error | rejected
    finished_at: float | None = None
    report_at: float | None = None
    room_gone_at: float | None = None
    auth_ok: bool | None = None
    status: str | None = None
    ended_reason: str | None = None
    ended_by: str | None = None
    turns: int | None = None
    duration_ms: int | None = None
    started_at: str | None = None
    platform_session_id: str | None = None
    integration_type: str | None = None
    transcript_messages: int | None = None
    joined_s: dict[str, float] = field(default_factory=dict)  # identity -> seconds after launch
    bridge_end_cause: str | None = None
    bridge_error: str | None = None
    # Single service only: its audio stream to the sink, and what its report says about it.
    audio_chunks: int | None = None
    audio_bytes: int | None = None
    audio_complete: bool | None = None
    audio_chunks_dropped: int | None = None
    error: str | None = None


@dataclass
class DriveConfig:
    spec: CallSpec
    schedule: list[tuple[int, float]]  # (concurrency target, hold seconds)
    out: Path
    launch_rate: float = 2.0
    call_timeout_s: float = 600.0
    drain: bool = True
    sink_host: str = "0.0.0.0"
    sink_port: int = 8090
    grafana_url: str | None = None
    label: str = "loadlab"
    #: Stop launching after this many calls (then drain), e.g. to run a dataset's worth of calls once.
    max_calls: int | None = None
    #: Call configs (`nva` blocks) used in turn instead of `spec.nva`, e.g. one per dataset scenario.
    variants: list[dict[str, Any]] | None = None
    system: str = "multi"  # multi (three services over LiveKit) | single (POST /simulations)
    worker_url: str | None = None
    callback_base: str = "http://host.docker.internal:8090"


class Driver:
    def __init__(
        self,
        cfg: DriveConfig,
        lk_url: str | None,
        lk_key: str | None,
        lk_secret: str | None,
        redis_url: str,
        enc_key: str,
    ):
        if cfg.system == "multi" and not (lk_url and lk_key and lk_secret):
            raise ValueError(
                "the three-service system needs LIVEKIT_URL, LIVEKIT_API_KEY and LIVEKIT_API_SECRET"
            )
        if cfg.system == "single" and not cfg.worker_url:
            raise ValueError("the single service needs --worker-url")
        self.cfg = cfg
        self._lk_url, self._lk_key, self._lk_secret = lk_url, lk_key, lk_secret
        self._redis_url = redis_url
        self._enc_key = enc_key
        self.rows: dict[str, CallRow] = {}
        self._active: dict[str, asyncio.Event] = {}
        self._tokens: dict[str, str] = {}
        self._calls_file = None
        self._step = 0
        self._target = 0
        self._webhooks_seen = False  # without webhooks, "nobody joined" cannot be told from "not observed"
        self._sink: Sink | None = None

    # --- sink callbacks -----------------------------------------------------------------------------------------

    def on_report(self, run_id: str, body: dict[str, Any], auth_ok: bool) -> None:
        row = self.rows.get(run_id)
        if row is None:
            return
        row.report_at = time.time()
        row.auth_ok = auth_ok
        row.status = body.get("status")
        # nva writes `endedReason`; the single service `endReason`, from the same vocabulary.
        row.ended_reason = body.get("endedReason") or body.get("endReason")
        row.ended_by = body.get("endedBy")
        metrics = body.get("metrics") or {}
        row.turns = metrics.get("turns")
        row.duration_ms = metrics.get("durationMs")
        row.started_at = body.get("startedAt")
        row.platform_session_id = body.get("platformSessionId")
        row.integration_type = body.get("integrationType")
        artifact = body.get("artifact") or {}
        messages = artifact.get("messages")
        row.transcript_messages = len(messages) if isinstance(messages, list) else None
        audio = body.get("audio")
        if isinstance(audio, dict):
            row.audio_complete = audio.get("complete")
            row.audio_chunks_dropped = audio.get("chunksDropped")
        self._finish(run_id, "report")

    def on_webhook(self, entry: dict[str, Any]) -> None:
        self._webhooks_seen = True
        room = (entry.get("room") or {}).get("name", "")
        if not room.startswith(ROOM_PREFIX):
            return
        row = self.rows.get(room[len(ROOM_PREFIX) :])
        if row is None:
            return
        participant = entry.get("participant") or {}
        identity = participant.get("identity")
        if entry.get("event") == "participant_joined" and identity:
            row.joined_s.setdefault(identity, round(entry["receivedAt"] - row.launched_at, 3))
        if entry.get("event") == "participant_left" and identity == "netra-bridge":
            attrs = participant.get("attributes") or {}
            row.bridge_end_cause = attrs.get("bridge.end_cause")
            row.bridge_error = attrs.get("bridge.error")

    # --- lifecycle ----------------------------------------------------------------------------------------------

    def _finish(self, run_id: str, outcome: str, error: str | None = None) -> None:
        row = self.rows[run_id]
        if row.outcome != "running":
            return
        row.outcome = outcome
        row.error = error
        row.finished_at = time.time()
        self._take_audio(row)
        done = self._active.pop(run_id, None)
        if done is not None:
            done.set()
        if self._calls_file is not None:
            self._calls_file.write(json.dumps(asdict(row), separators=(",", ":")) + "\n")
            self._calls_file.flush()

    def _take_audio(self, row: CallRow) -> None:
        counts = self._sink.audio.get(row.run_id) if self._sink is not None else None
        if counts is not None:
            row.audio_chunks, row.audio_bytes = counts[0], counts[1]

    async def _launch(
        self, lk: api.LiveKitAPI | None, rds: redis.asyncio.Redis | None, http: aiohttp.ClientSession
    ) -> None:
        run_id = new_run_id()
        row = CallRow(run_id=run_id, step=self._step, target=self._target, launched_at=time.time())
        # Several call configs (a dataset's scenarios) are used in turn, the same order on every run.
        spec = self.cfg.spec
        if self.cfg.variants:
            spec = dataclasses.replace(spec, nva=self.cfg.variants[len(self.rows) % len(self.cfg.variants)])
        self.rows[run_id] = row
        self._active[run_id] = asyncio.Event()
        try:
            if self.cfg.system == "single":
                assert self.cfg.worker_url is not None
                # The token is known before the POST returns: the worker can report a fast failure first.
                dispatched: Dispatched = await dispatch_single(
                    http,
                    self.cfg.worker_url,
                    spec,
                    self._enc_key,
                    run_id,
                    self.cfg.callback_base,
                    on_token=lambda token: self._tokens.__setitem__(run_id, token),
                )
            else:
                assert lk is not None and rds is not None
                dispatched = await dispatch_call(lk, rds, spec, self._enc_key, run_id)
            self._tokens[run_id] = dispatched.callback_token
        except Rejected as exc:
            log.warning("dispatch rejected for %s: %s (Retry-After %s)", run_id, exc, exc.retry_after)
            self._finish(run_id, "rejected", str(exc))
        except Exception as exc:  # noqa: BLE001 - a failed dispatch is a result to record, not a crash
            log.warning("dispatch failed for %s: %s", run_id, type(exc).__name__)
            self._finish(run_id, "dispatch_error", type(exc).__name__)

    async def _poll_timeouts(self) -> None:
        """Single service: no room to watch, so a call without a report ends at the hard timeout."""
        while True:
            await asyncio.sleep(POLL_S)
            now = time.time()
            for run_id in list(self._active):
                if now - self.rows[run_id].launched_at > self.cfg.call_timeout_s:
                    self._finish(run_id, "timeout")

    async def _poll_rooms(self, lk: api.LiveKitAPI) -> None:
        while True:
            await asyncio.sleep(POLL_S)
            active = list(self._active)
            if not active:
                continue
            try:
                resp = await lk.room.list_rooms(api.ListRoomsRequest(names=[ROOM_PREFIX + r for r in active]))
            except Exception as exc:  # noqa: BLE001 - a failed poll is retried next tick
                log.warning("list_rooms failed: %s", type(exc).__name__)
                continue
            alive = {r.name[len(ROOM_PREFIX) :] for r in resp.rooms}
            now = time.time()
            for run_id in active:
                row = self.rows[run_id]
                if run_id not in alive and row.room_gone_at is None:
                    row.room_gone_at = now
                if row.room_gone_at is not None and not row.joined_s and self._webhooks_seen:
                    # The room closed and no agent ever joined: LiveKit never served the dispatch.
                    self._finish(run_id, "not_served")
                elif row.room_gone_at is not None and now - row.room_gone_at > NO_REPORT_GRACE_S:
                    self._finish(run_id, "no_report")
                elif now - row.launched_at > self.cfg.call_timeout_s:
                    with contextlib.suppress(Exception):
                        await lk.room.delete_room(api.DeleteRoomRequest(room=ROOM_PREFIX + run_id))
                    self._finish(run_id, "timeout")

    async def _annotate(self, session: aiohttp.ClientSession, text: str) -> None:
        token = os.environ.get("GRAFANA_TOKEN")
        if not self.cfg.grafana_url or not token:
            return
        with contextlib.suppress(Exception):
            await session.post(
                f"{self.cfg.grafana_url.rstrip('/')}/api/annotations",
                json={"time": int(time.time() * 1000), "tags": ["loadlab", self.cfg.label], "text": text},
                headers={"Authorization": f"Bearer {token}"},
                timeout=aiohttp.ClientTimeout(total=5),
            )

    async def run(self) -> dict[str, Any]:
        cfg = self.cfg
        cfg.out.mkdir(parents=True, exist_ok=True)
        self._calls_file = (cfg.out / "calls.jsonl").open("a", encoding="utf-8")
        sink = Sink(
            cfg.out,
            tokens=self._tokens,
            lk_key=self._lk_key,
            lk_secret=self._lk_secret,
            on_report=self.on_report,
            on_webhook=self.on_webhook,
        )
        self._sink = sink
        runner = web.AppRunner(build_app(sink), access_log=None)
        await runner.setup()
        await web.TCPSite(runner, cfg.sink_host, cfg.sink_port).start()
        multi = cfg.system == "multi"
        rds = redis.asyncio.from_url(self._redis_url) if multi else None
        started = time.time()
        try:
            async with contextlib.AsyncExitStack() as stack:
                http = await stack.enter_async_context(aiohttp.ClientSession())
                lk = (
                    await stack.enter_async_context(
                        api.LiveKitAPI(self._lk_url, self._lk_key, self._lk_secret)
                    )
                    if multi
                    else None
                )
                poller = asyncio.create_task(
                    self._poll_rooms(lk) if lk is not None else self._poll_timeouts()
                )
                try:
                    for i, (target, hold_s) in enumerate(cfg.schedule, start=1):
                        self._step, self._target = i, target
                        log.info("step %d: %d concurrent calls for %.0f s", i, target, hold_s)
                        await self._annotate(http, f"{cfg.label} step {i}: {target} concurrent")
                        end = time.monotonic() + hold_s
                        while time.monotonic() < end:
                            if cfg.max_calls is not None and len(self.rows) >= cfg.max_calls:
                                break
                            if len(self._active) < target:
                                await self._launch(lk, rds, http)
                                await asyncio.sleep(1.0 / cfg.launch_rate)
                            else:
                                await asyncio.sleep(0.25)
                    await self._annotate(http, f"{cfg.label} ramp done, draining")
                    if cfg.drain:
                        log.info("draining %d calls", len(self._active))
                        await asyncio.gather(*(done.wait() for done in list(self._active.values())))
                finally:
                    poller.cancel()
        finally:
            if rds is not None:
                await rds.aclose()
            await runner.cleanup()
            sink.close()
            self._calls_file.close()
        rows = list(self.rows.values())
        for row in rows:  # audio chunks can land after the report
            self._take_audio(row)
        self._write_csv(rows)
        summary = summarize([asdict(r) for r in rows], started=started, ended=time.time())
        (cfg.out / "summary.json").write_text(json.dumps(summary, indent=2))
        return summary

    def _write_csv(self, rows: list[CallRow]) -> None:
        if not rows:
            return
        fields = [k for k in asdict(rows[0]) if k != "joined_s"] + ["joined_s"]
        with (self.cfg.out / "calls.csv").open("w", newline="", encoding="utf-8") as f:
            writer = csv.DictWriter(f, fieldnames=fields)
            writer.writeheader()
            for row in rows:
                d = asdict(row)
                d["joined_s"] = json.dumps(d["joined_s"])
                writer.writerow(d)


def parse_schedule(steps: str | None, hold_s: float, spike: int | None) -> list[tuple[int, float]]:
    if spike is not None:
        if spike < 1:
            raise ValueError("--spike must be at least 1")
        return [(spike, hold_s)]
    if not steps:
        raise ValueError("give --steps (e.g. 1,5,10) or --spike N")
    targets = [int(s) for s in steps.split(",") if s.strip()]
    if not targets or any(t < 1 for t in targets):
        raise ValueError("--steps must be positive integers")
    return [(t, hold_s) for t in targets]
