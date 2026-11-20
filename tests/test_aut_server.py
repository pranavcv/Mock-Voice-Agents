"""The mock AUT over a real websocket, with this test playing the bridge."""

from __future__ import annotations

import asyncio
import json
import math
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import aiohttp
import numpy as np
import pytest
from aiohttp.test_utils import TestServer

from loadlab.aut.profiles import AutProfile, Chaos, EventLevel, ProfileBook, ProfileError
from loadlab.aut.server import RecordSink, build_app
from loadlab.corpus import Corpus
from loadlab.dist import constant

RATE = 16000
FRAME = RATE * 2 // 50  # 20 ms


def speech_pcm(seconds: float, rate: int = RATE) -> bytes:
    t = np.arange(int(seconds * rate)) / rate
    env = np.clip(np.sin(2 * math.pi * 4 * t), 0.2, None)
    return (np.sin(2 * math.pi * 180 * t) * env * 0.3 * 32767).astype("<i2").tobytes()


FAST = AutProfile(
    name="fast",
    think=constant(30),
    tool_call_p=0.0,
    endpoint_ms=200,
    vad_start_ms=60,
    barge_in_ms=120,
    reprompt_after_s=30,
    lead_ms=40,
    buckets={"short": 1.0},
)


class Bridge:
    """Collects what the mock sends; streams uplink audio in real time like the bridge."""

    def __init__(self, ws: aiohttp.ClientWebSocketResponse) -> None:
        self.ws = ws
        self.events: list[dict[str, Any]] = []
        self.audio = 0
        self.audio_at: list[float] = []
        self.closed = asyncio.Event()
        self.changed = asyncio.Event()

    async def read(self) -> None:
        async for msg in self.ws:
            if msg.type == aiohttp.WSMsgType.BINARY:
                self.audio += len(msg.data)
                self.audio_at.append(time.monotonic())
            elif msg.type == aiohttp.WSMsgType.TEXT:
                self.events.append(json.loads(msg.data))
            self.changed.set()
        self.closed.set()
        self.changed.set()

    async def until(self, ready: Callable[[], bool], within: float = 10.0) -> None:
        async with asyncio.timeout(within):
            while not ready():
                self.changed.clear()
                await self.changed.wait()

    def types(self) -> list[str]:
        return [e["type"] for e in self.events]

    async def wait_for(self, kind: str, within: float = 10.0, count: int = 1) -> dict[str, Any]:
        await self.until(lambda: sum(1 for t in self.types() if t == kind) >= count, within)
        return [e for e in self.events if e["type"] == kind][count - 1]

    async def talk(self, pcm: bytes, rate: int = RATE) -> None:
        """Real-time uplink at `rate`: the bridge resamples to the rate the AUT announced in call.started."""
        frame = rate * 2 // 50
        t0 = time.monotonic()
        for i in range(0, len(pcm), frame):
            await asyncio.sleep(max(0.0, t0 + i / (rate * 2) - time.monotonic()))
            await self.ws.send_bytes(pcm[i : i + frame])


async def start(
    corpus: Corpus, tmp_path: Path, profiles: dict[str, AutProfile], token: str = ""
) -> tuple[TestServer, Path]:
    records = tmp_path / "aut.jsonl"
    server = TestServer(build_app(corpus, ProfileBook(profiles), RecordSink(records), token))
    await server.start_server()
    return server, records


async def test_conversation_greets_answers_and_hangs_up_on_bridge_hangup(
    aut_corpus: Corpus, tmp_path: Path
) -> None:
    server, records = await start(aut_corpus, tmp_path, {"fast": FAST})
    try:
        async with (
            aiohttp.ClientSession() as http,
            http.ws_connect(server.make_url("/ws?profile=fast&seed=5")) as ws,
        ):
            bridge = Bridge(ws)
            reader = asyncio.create_task(bridge.read())
            started = await bridge.wait_for("call.started")
            assert started["sampleRate"] == RATE and started["platformSessionId"].startswith("loadlab-")
            await bridge.wait_for("transcript.final")  # the greeting finished
            greeting_audio = bridge.audio
            assert greeting_audio > 0
            # the greeting was paced, not burst: it took about as long as it lasts
            span = bridge.audio_at[-1] - bridge.audio_at[0]
            assert span == pytest.approx(greeting_audio / (RATE * 2), abs=0.15)

            await bridge.talk(bytes(FRAME * 10) + speech_pcm(0.8) + bytes(int(RATE * 2 * 0.4)))
            user_line = await bridge.wait_for("transcript.final", count=2)
            assert user_line["role"] == "user"
            bot_line = await bridge.wait_for("transcript.final", count=3)
            assert bot_line["role"] == "bot" and bot_line["text"]
            assert "agent.state" in bridge.types() and "turn.metrics" in bridge.types()

            await ws.send_str(json.dumps({"type": "hangup"}))
            async with asyncio.timeout(5):
                await bridge.closed.wait()
            await reader
    finally:
        await server.close()
    record = json.loads(records.read_text().splitlines()[-1])
    assert record["end"] == "bridge_hangup"
    assert record["bot_turns"] == 2 and record["user_turns"] == 1
    assert len(record["persona_latency_ms"]) == 1
    assert record["uplink_frames"] > 0 and record["uplink_speech_s"] > 0.3


async def test_barge_in_cuts_audio_and_sends_speech_interrupted(aut_corpus: Corpus, tmp_path: Path) -> None:
    profile = FAST.model_copy(update={"name": "long", "buckets": {"medium": 1.0}})
    server, records = await start(aut_corpus, tmp_path, {"long": profile})
    try:
        async with (
            aiohttp.ClientSession() as http,
            http.ws_connect(server.make_url("/ws?profile=long")) as ws,
        ):
            bridge = Bridge(ws)
            reader = asyncio.create_task(bridge.read())
            await bridge.wait_for("speech.started")  # greeting (medium: 2-6 s) is playing
            await asyncio.sleep(0.4)
            await bridge.talk(speech_pcm(0.5))
            interrupted = await bridge.wait_for("speech.interrupted")
            assert interrupted["turnId"].endswith("-b1")
            final = await bridge.wait_for("transcript.final")
            assert final["role"] == "bot" and final.get("interrupted") is True
            await ws.close()
            await reader
    finally:
        await server.close()
    assert json.loads(records.read_text().splitlines()[-1])["interruptions"] == 1


async def test_aut_hangs_up_after_its_turn_target(aut_corpus: Corpus, tmp_path: Path) -> None:
    server, records = await start(aut_corpus, tmp_path, {"fast": FAST})
    try:
        async with (
            aiohttp.ClientSession() as http,
            http.ws_connect(server.make_url("/ws?profile=fast&turns=1-1")) as ws,
        ):
            bridge = Bridge(ws)
            reader = asyncio.create_task(bridge.read())
            await bridge.wait_for("transcript.final")
            await bridge.talk(speech_pcm(0.6) + bytes(int(RATE * 2 * 0.4)))
            ended = await bridge.wait_for("call.ended")
            assert ended["reason"] == "aut_ended"
            async with asyncio.timeout(5):
                await bridge.closed.wait()
            await reader
    finally:
        await server.close()
    assert json.loads(records.read_text().splitlines()[-1])["end"] == "aut_hangup"


async def test_query_overrides_rate_and_event_level(aut_corpus: Corpus, tmp_path: Path) -> None:
    server, _ = await start(aut_corpus, tmp_path, {"fast": FAST})
    try:
        async with aiohttp.ClientSession() as http:
            url = server.make_url("/anything?profile=fast&sr=48000&events=none&greet=0")
            async with http.ws_connect(url) as ws:
                bridge = Bridge(ws)
                reader = asyncio.create_task(bridge.read())
                assert (await bridge.wait_for("call.started"))["sampleRate"] == 48000
                await bridge.talk(speech_pcm(0.6, 48000) + bytes(48000 * 2 * 2 // 5), 48000)
                await bridge.until(lambda: bridge.audio > 0)
                await asyncio.sleep(0.3)
                assert set(bridge.types()) <= {"call.started", "speech.interrupted", "call.ended"}
                await ws.close()
                await reader
            async with http.get(server.make_url("/ws?profile=nope")) as resp:
                assert resp.status == 400
            async with http.get(server.make_url("/ws?sr=22050")) as resp:
                assert resp.status == 400
    finally:
        await server.close()


async def test_token_and_chaos_handshake(aut_corpus: Corpus, tmp_path: Path) -> None:
    flaky = FAST.model_copy(update={"name": "flaky", "chaos": Chaos(handshake_503=1.0)})
    server, _ = await start(aut_corpus, tmp_path, {"fast": FAST, "flaky": flaky}, token="s3cret")
    try:
        async with aiohttp.ClientSession() as http:
            async with http.get(server.make_url("/ws?profile=fast")) as resp:
                assert resp.status == 401
            headers = {"Authorization": "Bearer s3cret"}
            async with http.get(server.make_url("/ws?profile=flaky"), headers=headers) as resp:
                assert resp.status == 503
            async with http.ws_connect(server.make_url("/ws?profile=fast"), headers=headers) as ws:
                msg = await ws.receive_json(timeout=5)
                assert msg["type"] == "call.started"
            async with http.get(server.make_url("/metrics")) as resp:
                body = await resp.text()
                assert "loadlab_aut_handshakes_total" in body
    finally:
        await server.close()


def test_profile_book_resolves_yaml_and_rejects_bad_queries() -> None:
    book = ProfileBook.from_yaml(Path(__file__).parents[1] / "profiles" / "aut.yaml")
    profile, seed = book.resolve({"profile": "firehose", "turns": "3-5", "seed": "9"})
    assert profile.events == EventLevel.FIREHOSE and profile.turns == (3, 5) and seed == 9
    assert book.resolve({})[0].name == "default"
    for bad in ({"profile": "nope"}, {"turns": "5-1"}, {"sr": "abc"}, {"seed": "x"}, {"events": "loud"}):
        with pytest.raises(ProfileError):
            book.resolve(bad)
