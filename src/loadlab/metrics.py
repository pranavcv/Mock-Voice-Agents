"""Prometheus metrics for every loadlab server, plus an event-loop lag probe.

The mock AUT's metrics are the load test's outside view of our system: they measure what a customer's agent would
experience (uplink audio continuity, how long the persona takes to answer). The `loadlab_*_loop_lag` and pacer metrics
prove the mocks themselves were not the bottleneck: if they rise, scale the mocks out before trusting a result.
"""

from __future__ import annotations

import asyncio
import time

from aiohttp import web
from prometheus_client import CONTENT_TYPE_LATEST, Counter, Gauge, Histogram, generate_latest

LATENCY_BUCKETS = (0.05, 0.1, 0.2, 0.3, 0.5, 0.75, 1.0, 1.5, 2.0, 2.5, 3.0, 4.0, 5.0, 7.5, 10.0)
SMALL_BUCKETS = (0.001, 0.0025, 0.005, 0.01, 0.02, 0.04, 0.06, 0.1, 0.2, 0.5, 1.0)

# --- mock AUT -------------------------------------------------------------------------------------------------
AUT_ACTIVE = Gauge("loadlab_aut_active_calls", "Websocket calls currently open on the mock AUT", ["profile"])
AUT_CALLS = Counter("loadlab_aut_calls_total", "Mock AUT calls by how they ended", ["profile", "end"])
AUT_HANDSHAKES = Counter("loadlab_aut_handshakes_total", "Websocket handshakes by result", ["result"])
AUT_PERSONA_LATENCY = Histogram(
    "loadlab_aut_persona_response_seconds",
    "From the end of the AUT's speech to the start of the persona's reply, as heard on the uplink",
    ["profile"],
    buckets=LATENCY_BUCKETS,
)
AUT_UPLINK_GAP = Histogram(
    "loadlab_aut_uplink_interarrival_seconds",
    "Time between consecutive uplink audio frames from the bridge",
    buckets=SMALL_BUCKETS,
)
AUT_UPLINK_GAPS_OVER_100MS = Counter(
    "loadlab_aut_uplink_gaps_over_100ms_total", "Uplink frame gaps longer than 100 ms"
)
AUT_UPLINK_BYTES = Counter("loadlab_aut_uplink_bytes_total", "Uplink audio bytes received")
AUT_DOWNLINK_BYTES = Counter("loadlab_aut_downlink_bytes_total", "Downlink audio bytes sent")
AUT_PACER_LATENESS = Histogram(
    "loadlab_aut_pacer_lateness_seconds",
    "How far past its playout time the mock sent a downlink frame; 0 unless the mock fell behind (mock health)",
    buckets=SMALL_BUCKETS,
)
AUT_INTERRUPTIONS = Counter("loadlab_aut_interruptions_total", "Times the persona barged in on the AUT")
AUT_REPROMPTS = Counter("loadlab_aut_reprompts_total", "Times the AUT reprompted after silence")
AUT_EVENTS = Counter("loadlab_aut_events_sent_total", "JSON events sent to the bridge", ["type"])
AUT_BOT_TURNS = Counter("loadlab_aut_bot_turns_total", "AUT utterances started")

# --- fake providers -------------------------------------------------------------------------------------------
PROV_REQUESTS = Counter(
    "loadlab_provider_requests_total", "Fake provider requests", ["endpoint", "profile", "status"]
)
PROV_INFLIGHT = Gauge("loadlab_provider_inflight", "Fake provider requests in flight", ["endpoint"])
PROV_RESPONSE = Histogram(
    "loadlab_provider_response_seconds",
    "Whole fake response time, streaming included",
    ["endpoint", "profile"],
    buckets=LATENCY_BUCKETS,
)
PROV_FAULTS = Counter("loadlab_provider_faults_total", "Injected faults", ["endpoint", "kind"])
PROV_END_CALLS = Counter(
    "loadlab_provider_end_call_tool_calls_total", "end_call tool calls emitted", ["goal"]
)
PROV_TTS_AUDIO = Counter("loadlab_provider_tts_audio_seconds_total", "Seconds of TTS audio served")
PROV_STT_AUDIO = Counter("loadlab_provider_stt_audio_seconds_total", "Seconds of audio received for STT")

# --- shared ---------------------------------------------------------------------------------------------------
LOOP_LAG = Histogram(
    "loadlab_loop_lag_seconds", "Event-loop lag of this loadlab process", ["component"], buckets=SMALL_BUCKETS
)


async def metrics_handler(_: web.Request) -> web.Response:
    return web.Response(body=generate_latest(), headers={"Content-Type": CONTENT_TYPE_LATEST})


async def health_handler(_: web.Request) -> web.Response:
    return web.json_response({"ok": True})


async def loop_lag_probe(component: str, interval_s: float = 0.25) -> None:
    """Sleep for `interval_s` forever and record how late each wake-up was."""
    hist = LOOP_LAG.labels(component)
    while True:
        start = time.perf_counter()
        await asyncio.sleep(interval_s)
        hist.observe(max(0.0, time.perf_counter() - start - interval_s))


_LAG_TASK = web.AppKey("loop_lag_task", asyncio.Task[None])


def add_common_routes(app: web.Application, component: str) -> None:
    app.router.add_get("/metrics", metrics_handler)
    app.router.add_get("/healthz", health_handler)

    async def _start_probe(app: web.Application) -> None:
        app[_LAG_TASK] = asyncio.create_task(loop_lag_probe(component))

    async def _stop_probe(app: web.Application) -> None:
        app[_LAG_TASK].cancel()

    app.on_startup.append(_start_probe)
    app.on_cleanup.append(_stop_probe)
