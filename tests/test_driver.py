from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from aiohttp import ClientSession
from aiohttp.test_utils import TestServer
from bridge.config.crypto import decrypt
from bridge.config.models import BridgeConfig

from loadlab.driver.backend import AGENTS, CallSpec, default_nva, dispatch_call, with_overrides
from loadlab.driver.run import parse_schedule
from loadlab.driver.sink import REPORT_PATH, Sink, build_app
from loadlab.driver.summary import pct, summarize
from loadlab.driver.verify import aut_stats

KEY = "957f683996fb6344f724c6ed113794bb5aae8e7d41bf1f759068940229b74dd0"


class FakeRedis:
    def __init__(self) -> None:
        self.data: dict[str, str] = {}

    async def set(self, key: str, value: str, ex: int) -> None:
        assert ex > 0
        self.data[key] = value


class Recorder:
    def __init__(self) -> None:
        self.calls: list[Any] = []

    async def create_room(self, req: Any) -> None:
        self.calls.append(("room", req))

    async def create_dispatch(self, req: Any) -> None:
        self.calls.append(("dispatch", req))


class FakeLiveKit:
    def __init__(self) -> None:
        self.room = Recorder()
        self.agent_dispatch = self.room


async def test_dispatch_writes_what_nva_and_the_bridge_read() -> None:
    lk, rds = FakeLiveKit(), FakeRedis()
    nva = with_overrides(default_nva("http://fake:8766/v1"), max_duration_s=60, max_turns=8)
    spec = CallSpec(aut_url="ws://aut:8765/ws?profile=realistic", nva=nva, aut_token="tok")
    d = await dispatch_call(lk, rds, spec, KEY, "lt123")  # type: ignore[arg-type]

    assert d.room == "test-run-lt123"
    bridge_cfg = BridgeConfig.model_validate(
        json.loads(rds.data["run:lt123:bridge"]), context={"encryption_key": KEY}
    )
    assert bridge_cfg.test_run_item_id == "lt123"
    secrets = json.loads(rds.data["run:lt123:nva"])
    assert secrets["callbackToken"] == d.callback_token
    assert all(decrypt(secrets[s]["apiKey"], KEY) for s in ("stt", "llm", "tts"))

    kinds = [k for k, _ in lk.room.calls]
    assert kinds == ["room", "dispatch", "dispatch", "dispatch"]
    room_req = lk.room.calls[0][1]
    meta = json.loads(room_req.metadata)
    assert meta["session_id"] == "lt123" and meta["nva"]["limits"]["maxTurns"] == 8
    assert meta["nva"]["pipeline"]["tts"]["baseUrl"] == "http://fake:8766/v1"
    dispatched = {req.agent_name: req.metadata for _, req in lk.room.calls[1:]}
    assert set(dispatched) == set(AGENTS) and "netra-recorder" in dispatched
    assert json.loads(dispatched["netra-bridge"]) == {"testRunItemId": "lt123"}


async def test_sink_checks_the_callback_token(tmp_path: Path) -> None:
    got: list[tuple[str, bool]] = []
    sink = Sink(tmp_path, tokens={"lt1": "good"}, on_report=lambda r, _b, ok: got.append((r, ok)))
    server = TestServer(build_app(sink))
    await server.start_server()
    try:
        async with ClientSession() as http:
            body = {"type": "end-of-call-report", "call": {"id": "lt1"}, "status": "completed"}
            for token in ("good", "bad"):
                async with http.post(
                    server.make_url(REPORT_PATH), json=body, headers={"Authorization": f"Bearer {token}"}
                ) as resp:
                    assert resp.status == 200
            async with http.post(server.make_url(REPORT_PATH), json={"call": {}}) as resp:
                assert resp.status == 400
            async with http.post(server.make_url("/livekit/webhook"), data="{}") as resp:
                assert resp.status == 503  # no LiveKit key configured: refuse rather than trust
    finally:
        await server.close()
        sink.close()
    assert got == [("lt1", True), ("lt1", False)]
    assert len((tmp_path / "reports.jsonl").read_text().splitlines()) == 2


def test_schedule_parsing() -> None:
    assert parse_schedule("1,5, 10", 60, None) == [(1, 60), (5, 60), (10, 60)]
    assert parse_schedule(None, 30, 40) == [(40, 30)]
    for steps, spike in (("0,1", None), (None, None), (None, 0)):
        with pytest.raises(ValueError):
            parse_schedule(steps, 10, spike)


def row(run_id: str, step: int, **kw: Any) -> dict[str, Any]:
    base = {
        "run_id": run_id,
        "step": step,
        "target": step * 5,
        "launched_at": 1000.0,
        "outcome": "report",
        "status": "completed",
        "ended_reason": "goal_reached",
        "joined_s": {"netra-bridge": 1.5},
    }
    return {**base, **kw}


def test_summary_counts_health_per_step() -> None:
    rows = [
        row("a", 1, started_at="1970-01-01T00:16:43Z", duration_ms=60000, turns=8),
        row("b", 1, ended_reason="error", status="failed"),
        row("c", 2, outcome="no_report", status=None, ended_reason=None),
        row("d", 2, outcome="running"),
    ]
    s = summarize(rows, started=0, ended=1)
    assert s["steps"]["1"]["success_rate"] == 0.5
    assert s["steps"]["1"]["launch_to_first_audio_s"]["p50"] == 3.0
    assert s["steps"]["2"]["finished"] == 1 and s["steps"]["2"]["success_rate"] == 0.0
    assert s["overall"]["join_s"]["netra-bridge"]["p95"] == 1.5
    assert pct([], 0.5) is None and pct([1, 2, 3, 4], 0.5) == 2.5


def test_verify_joins_aut_records_by_session() -> None:
    rows = [row("a", 1, platform_session_id="loadlab-x"), row("b", 1, platform_session_id=None)]
    aut = [
        {
            "session_id": "loadlab-x",
            "persona_latency_ms": [2500.0, 3100.0],
            "uplink_gaps_over_100ms": 1,
            "uplink_frames": 1000,
            "uplink_speech_s": 12.0,
            "interruptions": 0,
            "pacer_max_late_ms": 2.0,
        }
    ]
    stats = aut_stats(rows, aut)["1"]
    assert stats["aut_records_matched"] == "1/2"
    assert stats["persona_response_s"]["p50"] == 2.8
    assert stats["uplink_gap_rate"] == 0.001 and stats["calls_persona_never_heard"] == 0


# --- single service ---------------------------------------------------------------------------------------------


def _free_port() -> int:
    import socket

    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def test_single_payload_matches_the_dispatch_contract() -> None:
    from loadlab.driver.backend import single_payload

    nva = with_overrides(default_nva("http://fake:8766/v1"), max_duration_s=60, max_turns=8)
    spec = CallSpec(aut_url="ws://aut:8765/ws?profile=realistic", nva=nva, aut_token="tok")
    body = single_payload(spec, KEY, "lt9", "http://sink/single/callback/lt9", "cbtok")

    # The fields `worker-dispatch.contract.ts` (combat-ai-core 6622ffc2) requires, in its shape.
    assert body["testRunItemId"] == "lt9"
    assert body["callSetup"]["platform"] == "websocket"
    assert body["callSetup"]["url"] == spec.aut_url
    assert decrypt(body["callSetup"]["encryptedAuthToken"], KEY) == "tok"
    assert body["callback"] == {"url": "http://sink/single/callback/lt9", "token": "cbtok"}
    assert body["limits"]["maxDurationSeconds"] == 60 and body["limits"]["maxTurns"] == 8
    for stage in ("stt", "llm", "tts"):
        assert body["pipeline"][stage]["provider"] == "openai"
        assert body["pipeline"][stage]["baseUrl"] == "http://fake:8766/v1"
        assert decrypt(body["pipeline"][stage]["encryptedApiKey"], KEY)
    assert body["pipeline"]["tts"]["voice"] == "alloy"
    # The same scenario and persona the three services get, so both systems run the same call.
    assert body["scenario"] == nva["scenario"] and body["persona"] == nva["persona"]


async def test_dispatch_single_raises_rejected_on_503() -> None:
    from aiohttp import web

    from loadlab.driver.backend import Rejected, dispatch_single

    async def full(_: web.Request) -> web.Response:
        return web.json_response({"detail": "5/5 calls in flight"}, status=503, headers={"Retry-After": "30"})

    app = web.Application()
    app.router.add_post("/simulations", full)
    spec = CallSpec(aut_url="ws://aut/ws", nva=default_nva("http://fake/v1"))
    async with TestServer(app) as server, ClientSession() as http:
        with pytest.raises(Rejected) as err:
            await dispatch_single(http, str(server.make_url("")), spec, KEY, "lt1", "http://sink")
    assert err.value.status == 503 and err.value.retry_after == "30"


async def test_driver_runs_the_single_service_through_its_callback(tmp_path: Path) -> None:
    import asyncio

    from aiohttp import web

    from loadlab.driver.run import DriveConfig, Driver

    seen_auth: list[str] = []
    tasks: set[asyncio.Task[None]] = set()

    async def call(body: dict[str, Any]) -> None:
        url, token = body["callback"]["url"], body["callback"]["token"]
        headers = {"Authorization": f"Bearer {token}"}
        async with ClientSession() as http:
            for _ in range(3):
                await http.post(f"{url}/audio", data=b"\0" * 640, headers=headers)
            report = {
                "status": "completed",
                "endReason": "max_duration",
                "endedBy": "worker",
                "startedAt": "2026-11-21T00:00:00+00:00",
                "metrics": {"turns": 4, "durationMs": 1000},
                "platformSessionId": "aut-1",
                "audio": {"complete": True, "chunksSent": 3, "chunksDropped": 0},
            }
            await http.post(url, json=report, headers=headers)

    async def simulations(request: web.Request) -> web.Response:
        seen_auth.append(request.headers.get("Authorization", ""))
        task = asyncio.create_task(call(await request.json()))
        tasks.add(task)
        task.add_done_callback(tasks.discard)
        return web.json_response({"accepted": True}, status=202)

    app = web.Application()
    app.router.add_post("/simulations", simulations)
    sink_port = _free_port()
    async with TestServer(app) as worker:
        cfg = DriveConfig(
            spec=CallSpec(aut_url="ws://aut/ws", nva=default_nva("http://fake/v1")),
            schedule=[(1, 0.5)],
            out=tmp_path,
            launch_rate=50.0,
            sink_host="127.0.0.1",
            sink_port=sink_port,
            system="single",
            worker_url=str(worker.make_url("")),
            callback_base=f"http://127.0.0.1:{sink_port}",
        )
        summary = await Driver(cfg, None, None, None, "redis://unused", KEY).run()

    assert seen_auth and all(a == f"Bearer {KEY}" for a in seen_auth)
    overall = summary["overall"]
    assert overall["calls"] >= 1 and overall["healthy"] == overall["calls"]
    assert overall["report_auth_failures"] == 0
    rows = [json.loads(line) for line in (tmp_path / "calls.jsonl").read_text().splitlines()]
    assert all(r["ended_reason"] == "max_duration" and r["audio_complete"] is True for r in rows)
    assert all(r["audio_chunks"] == 3 and r["audio_bytes"] == 3 * 640 for r in rows)


async def test_driver_stops_at_max_calls_and_uses_the_configs_in_turn(tmp_path: Path) -> None:
    import asyncio

    from aiohttp import web

    from loadlab.driver.run import DriveConfig, Driver

    scenarios: list[str] = []
    tasks: set[asyncio.Task[None]] = set()

    async def call(body: dict[str, Any]) -> None:
        headers = {"Authorization": f"Bearer {body['callback']['token']}"}
        report = {
            "status": "completed",
            "endReason": "max_duration",
            "metrics": {"turns": 1, "durationMs": 1},
        }
        async with ClientSession() as http:
            await http.post(body["callback"]["url"], json=report, headers=headers)

    async def simulations(request: web.Request) -> web.Response:
        body = await request.json()
        scenarios.append(body["scenario"]["text"])
        task = asyncio.create_task(call(body))
        tasks.add(task)
        task.add_done_callback(tasks.discard)
        return web.json_response({"accepted": True}, status=202)

    app = web.Application()
    app.router.add_post("/simulations", simulations)
    base = default_nva("http://fake/v1")
    variants = [{**base, "scenario": {"text": f"scenario {i}"}} for i in range(2)]
    sink_port = _free_port()
    async with TestServer(app) as worker:
        cfg = DriveConfig(
            spec=CallSpec(aut_url="ws://aut/ws", nva=variants[0]),
            schedule=[(2, 5.0)],
            out=tmp_path,
            launch_rate=50.0,
            sink_host="127.0.0.1",
            sink_port=sink_port,
            system="single",
            worker_url=str(worker.make_url("")),
            callback_base=f"http://127.0.0.1:{sink_port}",
            max_calls=3,
            variants=variants,
        )
        summary = await Driver(cfg, None, None, None, "redis://unused", KEY).run()

    assert summary["overall"]["calls"] == 3
    assert scenarios == ["scenario 0", "scenario 1", "scenario 0"]
