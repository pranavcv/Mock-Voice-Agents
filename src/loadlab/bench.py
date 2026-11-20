"""Load-test the mock AUT itself, with no LiveKit: N fake bridges, each streaming persona speech in real time.

    loadlab bench --url ws://127.0.0.1:8765/ws?profile=realistic --connections 300 --seconds 120 --corpus corpus-data

Each connection behaves like the bridge: continuous 10 ms uplink frames (persona clips with pauses, silence between),
reads everything the mock sends, answers the mock's hangup by closing, sends `{"type":"hangup"}` at the end. Prints
per-connection totals and the mock's own health from its /metrics. Run it before a campaign: the mock must stay well
under its CPU budget with low pacer lateness at the largest concurrency you plan, or results measure the mock.
"""

from __future__ import annotations

import asyncio
import json
import random
import time
from dataclasses import dataclass, field
from typing import Any

import aiohttp

from loadlab.corpus import Corpus, Role, pcm_key

UPLINK_RATE = 16000
FRAME_BYTES = UPLINK_RATE * 2 // 100  # 10 ms, like LiveKit's native frames


@dataclass
class BenchResult:
    connections: int = 0
    failed: int = 0
    downlink_bytes: int = 0
    events: dict[str, int] = field(default_factory=dict)
    aut_hangups: int = 0
    errors: list[str] = field(default_factory=list)


async def _uplink(
    ws: aiohttp.ClientWebSocketResponse, corpus: Corpus, rng: random.Random, end: float
) -> None:
    """Persona clips separated by 1.5-4 s of silence, paced on an absolute 10 ms schedule."""
    t0 = time.monotonic()
    sent = 0
    buffer = memoryview(b"")
    pos = 0
    while time.monotonic() < end and not ws.closed:
        if pos >= len(buffer):
            pause = bytes(int(rng.uniform(1.5, 4.0) * UPLINK_RATE) * 2)
            clip = corpus.pick(Role.PERSONA, rng, {"short": 0.4, "medium": 0.5, "long": 0.1})
            buffer = memoryview(pause + corpus.audio(clip, pcm_key(UPLINK_RATE)))
            pos = 0
        frame = bytes(buffer[pos : pos + FRAME_BYTES])  # an offset, not re-slicing the rest: O(1) per frame
        pos += FRAME_BYTES
        due = t0 + sent * 0.01
        delay = due - time.monotonic()
        if delay > 0:
            await asyncio.sleep(delay)
        await ws.send_bytes(frame.ljust(FRAME_BYTES, b"\0"))
        sent += 1


async def _one(
    session: aiohttp.ClientSession, url: str, corpus: Corpus, seconds: float, seed: int, result: BenchResult
) -> None:
    rng = random.Random(seed)
    end = time.monotonic() + seconds
    try:
        async with session.ws_connect(url, heartbeat=None) as ws:
            result.connections += 1
            sender = asyncio.create_task(_uplink(ws, corpus, rng, end))
            try:
                async with asyncio.timeout(seconds + 10):
                    async for msg in ws:
                        if msg.type == aiohttp.WSMsgType.BINARY:
                            result.downlink_bytes += len(msg.data)
                        elif msg.type == aiohttp.WSMsgType.TEXT:
                            data: Any = json.loads(msg.data) if msg.data.startswith("{") else {}
                            kind = str(data.get("type", "_raw"))
                            result.events[kind] = result.events.get(kind, 0) + 1
                            if kind == "call.ended":
                                result.aut_hangups += 1
                                break
                        if time.monotonic() >= end:
                            await ws.send_str(json.dumps({"type": "hangup"}))
                            break
            except TimeoutError:
                pass
            finally:
                sender.cancel()
                await asyncio.gather(sender, return_exceptions=True)
    except (aiohttp.ClientError, OSError) as exc:
        result.failed += 1
        result.errors.append(type(exc).__name__)


async def bench(url: str, corpus: Corpus, connections: int, seconds: float, ramp_s: float) -> BenchResult:
    result = BenchResult()
    async with aiohttp.ClientSession() as session:
        tasks = []
        for i in range(connections):
            tasks.append(asyncio.create_task(_one(session, url, corpus, seconds, i, result)))
            await asyncio.sleep(ramp_s / max(connections, 1))
        await asyncio.gather(*tasks)
    return result
