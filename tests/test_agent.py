"""The mock custom agent over a real websocket, with the real mock models behind it and this test playing nva."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Any

import aiohttp
import pytest
from aiohttp.test_utils import TestServer

from loadlab.agent.pipeline import Models
from loadlab.agent.profiles import AgentProfile, EventLevel, ProfileBook, ProfileError
from loadlab.agent.server import build_app as agent_app
from loadlab.corpus import Role
from loadlab.models.app import build_app as models_app
from loadlab.models.engine import Engine, Utterance

RATE = 16000
FRAME = RATE * 2 // 50  # 20 ms
FAST = AgentProfile(
    name="fast", endpoint_ms=300, vad_start_ms=60, barge_in_ms=150, tool_call_p=0.0, lead_ms=40
)


@dataclass
class Stack:
    url: str
    engine: Engine


@pytest.fixture
async def stack(engine: Engine) -> AsyncIterator[Stack]:
    models = TestServer(models_app(engine))
    await models.start_server()
    client = Models(str(models.make_url("/openai/v1")))
    agent = TestServer(agent_app(ProfileBook({"fast": FAST}), client, token="secret"))
    await agent.start_server()
    yield Stack(str(agent.make_url("/ws")), engine)
    await agent.close()
    await models.close()
    await client.close()


class Nva:
    """What nva does on the line: reads events and audio, and speaks lines as its TTS would."""

    def __init__(self, ws: aiohttp.ClientWebSocketResponse) -> None:
        self.ws = ws
        self.events: list[dict[str, Any]] = []
        self.audio = 0

    async def until(self, match: Any, wait_s: float = 20.0) -> dict[str, Any]:
        async def read() -> dict[str, Any]:
            async for msg in self.ws:
                if msg.type == aiohttp.WSMsgType.BINARY:
                    self.audio += len(msg.data)
                elif msg.type == aiohttp.WSMsgType.TEXT:
                    event = json.loads(msg.data)
                    self.events.append(event)
                    if match(event):
                        return event
            raise AssertionError(f"socket closed; got {[e['type'] for e in self.events]}")

        return await asyncio.wait_for(read(), wait_s)

    async def say(self, pcm: bytes) -> None:
        for i in range(0, len(pcm), FRAME):
            await self.ws.send_bytes(pcm[i : i + FRAME])
            await asyncio.sleep(0.002)


def bot_final(event: dict[str, Any]) -> bool:
    return event["type"] == "transcript.final" and event["role"] == "bot"


def caller_line(engine: Engine) -> tuple[str, bytes]:
    """A line nva's TTS just said (recorded as spoken), then quiet so the agent's VAD ends the turn."""
    clip = engine.corpus.clips(Role.PERSONA)[2]
    engine.spoken.add(clip.text, clip.duration_s)
    return clip.text, engine.pcm(Utterance(clip), RATE) + bytes(RATE * 2)


async def test_a_turn_goes_through_stt_llm_and_tts(stack: Stack) -> None:
    async with (
        aiohttp.ClientSession() as http,
        http.ws_connect(f"{stack.url}?profile=fast", headers={"Authorization": "Bearer secret"}) as ws,
    ):
        nva = Nva(ws)
        started = await nva.until(lambda e: e["type"] == "call.started")
        assert started["callId"] == started["platformSessionId"] and started["sampleRate"] == RATE
        greeting = await nva.until(bot_final)
        assert stack.engine.corpus.by_text(Role.AUT, greeting["text"]) is not None  # an agent line
        assert nva.audio > RATE  # and it was spoken

        text, pcm = caller_line(stack.engine)
        await nva.say(pcm)
        heard = await nva.until(lambda e: e["type"] == "transcript.final" and e["role"] == "user")
        assert heard["text"] == text  # the agent's STT heard exactly what the caller said
        answer = await nva.until(bot_final)
        assert answer["text"] and answer["segmentId"] != greeting["segmentId"]
        assert any(e["type"] == "turn.metrics" for e in nva.events)


async def test_the_agent_hangs_up_when_its_llm_ends_the_call(stack: Stack) -> None:
    ender = stack.engine.book.profiles["ender"].model_copy(update={"end_call_after_turns": 1})
    stack.engine.book.profiles["quick-ender"] = ender
    stack.engine.book.models["loadlab-agent"] = "quick-ender"
    async with (
        aiohttp.ClientSession() as http,
        http.ws_connect(f"{stack.url}?profile=fast", headers={"Authorization": "Bearer secret"}) as ws,
    ):
        nva = Nva(ws)
        await nva.until(bot_final)
        _, pcm = caller_line(stack.engine)
        await nva.say(pcm)
        ended = await nva.until(lambda e: e["type"] == "call.ended", wait_s=30)
        assert ended["reason"] == "aut_ended"


async def test_the_handshake_checks_the_token_and_the_profile(stack: Stack) -> None:
    async with aiohttp.ClientSession() as http:
        with pytest.raises(aiohttp.WSServerHandshakeError) as unauthorized:
            await http.ws_connect(stack.url)
        assert unauthorized.value.status == 401
        with pytest.raises(aiohttp.WSServerHandshakeError) as bad:
            await http.ws_connect(f"{stack.url}?profile=nope", headers={"Authorization": "Bearer secret"})
        assert bad.value.status == 400


def test_profiles_resolve_with_query_overrides() -> None:
    book = ProfileBook({"fast": FAST})
    assert book.resolve({}).name == "default"
    p = book.resolve({"profile": "fast", "sr": "8000", "greet": "false", "events": "minimal"})
    assert (p.sample_rate, p.greet, p.events) == (8000, False, EventLevel.MINIMAL)
    assert book.resolve({"started": "false"}).started is False
    with pytest.raises(ProfileError):
        book.resolve({"sr": "11025"})
    with pytest.raises(ProfileError):
        book.resolve({"profile": "missing"})
