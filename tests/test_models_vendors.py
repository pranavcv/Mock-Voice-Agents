"""Deepgram, Cartesia and Smallest mocks, driven by the real LiveKit plugins at the worker's pin.

Each STT test streams one recorded line (registered as spoken, as a TTS would) and expects that line back as the
final transcript; each TTS test expects audio frames and a clean end of stream. A wire-format drift in a plugin
fails here, not in a load test.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable

import aiohttp
import pytest
from aiohttp.test_utils import TestServer
from livekit import rtc
from livekit.agents import stt, tts
from livekit.plugins import cartesia, deepgram, smallestai

from loadlab.corpus import Role
from loadlab.models.app import build_app
from loadlab.models.engine import Engine, Utterance

RATE = 16000


@pytest.fixture
async def base(engine: Engine) -> AsyncIterator[str]:
    server = TestServer(build_app(engine))
    await server.start_server()
    yield str(server.make_url("")).rstrip("/")
    await server.close()


@pytest.fixture
async def http() -> AsyncIterator[aiohttp.ClientSession]:
    async with aiohttp.ClientSession() as session:
        yield session


def spoken_line(engine: Engine) -> tuple[str, bytes]:
    """A caller line, as the other side's TTS just said it, plus quiet so it endpoints."""
    clip = engine.corpus.clips(Role.PERSONA)[1]
    engine.spoken.add(clip.text, clip.duration_s)
    return clip.text, engine.pcm(Utterance(clip), RATE) + bytes(RATE * 2)


async def transcribe(model: stt.STT, pcm: bytes) -> list[stt.SpeechEvent]:
    stream = model.stream()
    step = RATE // 50 * 2  # 20 ms frames
    for i in range(0, len(pcm) - step + 1, step):
        stream.push_frame(rtc.AudioFrame(pcm[i : i + step], RATE, 1, step // 2))
        await asyncio.sleep(0.001)  # streamed, as a call is, rather than handed over in one go
    stream.end_input()
    events = [event async for event in stream]
    await stream.aclose()
    return events


def finals(events: list[stt.SpeechEvent]) -> list[str]:
    return [
        e.alternatives[0].text
        for e in events
        if e.type == stt.SpeechEventType.FINAL_TRANSCRIPT and e.alternatives and e.alternatives[0].text
    ]


async def synthesize(model: tts.TTS, text: str) -> tuple[int, int]:
    """(bytes of audio, sample rate) for one segment."""
    stream = model.stream()
    stream.push_text(text)
    stream.flush()
    stream.end_input()
    size, rate = 0, 0
    async for event in stream:
        size += len(bytes(event.frame.data))
        rate = event.frame.sample_rate
    await stream.aclose()
    return size, rate


STTS: dict[str, Callable[[str, aiohttp.ClientSession], stt.STT]] = {
    "deepgram": lambda b, s: deepgram.STT(api_key="x", base_url=f"{b}/deepgram/v1/listen", http_session=s),
    "cartesia": lambda b, s: cartesia.STT(
        api_key="x", model="ink-whisper", base_url=f"{b}/cartesia", http_session=s
    ),
    "smallest": lambda b, s: smallestai.STT(api_key="x", base_url=f"{b}/smallest/waves/v1", http_session=s),
}

TTSS: dict[str, Callable[[str, aiohttp.ClientSession], tts.TTS]] = {
    "deepgram": lambda b, s: deepgram.TTS(api_key="x", base_url=f"{b}/deepgram/v1/speak", http_session=s),
    "cartesia": lambda b, s: cartesia.TTS(
        api_key="x", model="sonic-2", base_url=f"{b}/cartesia", http_session=s
    ),
    "smallest": lambda b, s: smallestai.TTS(
        api_key="x",
        base_url=f"{b}/smallest/waves/v1",
        ws_url=f"{b.replace('http', 'ws', 1)}/smallest/waves/v1/tts/live",
        http_session=s,
    ),
}


@pytest.mark.parametrize("vendor", sorted(STTS))
async def test_streaming_stt_returns_what_was_said(
    vendor: str, base: str, http: aiohttp.ClientSession, engine: Engine
) -> None:
    text, pcm = spoken_line(engine)
    events = await transcribe(STTS[vendor](base, http), pcm)
    assert text in finals(events)
    assert any(e.type == stt.SpeechEventType.START_OF_SPEECH for e in events)


@pytest.mark.parametrize("vendor", sorted(TTSS))
async def test_streaming_tts_sends_audio_and_ends(
    vendor: str, base: str, http: aiohttp.ClientSession, engine: Engine
) -> None:
    clip = engine.corpus.clips(Role.AUT)[0]
    size, rate = await synthesize(TTSS[vendor](base, http), clip.text)
    assert rate == 24000
    # About the clip's length of 24 kHz 16-bit audio.
    assert size >= int(clip.duration_s * 24000 * 2 * 0.9)
