"""Cartesia, as livekit-plugins-cartesia calls it. Base URL: `<host>/cartesia`.

- `WS /stt/websocket`: pcm_s16le audio in (rate from `sample_rate`). Out: `transcript` interims while speech
  continues and a final one (`is_final`) when it ends. Plain-text `finalize` answers a final and `flush_done`;
  `close` answers a final and `done`, then closes.
- `WS /tts/websocket`: one JSON message per sentence under a `context_id`, `continue: false` closing the context.
  Each sentence is spoken as it arrives (`chunk` frames, base64 PCM at `output_format.sample_rate`, plus
  `timestamps` when asked), then `done` once the context closes. `{"context_id", "cancel": true}` stops it.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import random
import uuid
from typing import Any

from aiohttp import WSMsgType, web

from loadlab.models.engine import Engine, role_for_model
from loadlab.models.openai_api import ENGINE
from loadlab.models.stream import Cue, Mark, Segmenter, paced, timed_words


def _transcript(text: str, cue: Cue, request_id: str, *, final: bool) -> str:
    timed = timed_words(text, cue.start_s, cue.span_s)
    return json.dumps(
        {
            "type": "transcript",
            "request_id": request_id,
            "is_final": final,
            "text": text,
            "duration": round(cue.span_s, 3),
            "language": "en",
            "words": [{"word": w, "start": s, "end": e} for w, s, e in timed],
        }
    )


async def stt(request: web.Request) -> web.WebSocketResponse:
    engine: Engine = request.app[ENGINE]
    profile = engine.profile(request.query.get("model"))
    rate = int(request.query.get("sample_rate", "16000"))
    request_id = str(uuid.uuid4())
    ws = web.WebSocketResponse(heartbeat=None, autoping=True)
    await ws.prepare(request)
    seg = Segmenter(rate, profile.stt_endpoint_ms)

    async def final(cue: Cue) -> None:
        text = engine.hear(cue.span_s, key=f"{request_id}:{cue.start_s}")
        await ws.send_str(_transcript(text, cue, request_id, final=True))

    async for msg in ws:
        if msg.type == WSMsgType.BINARY:
            for cue in seg.feed(msg.data):
                if cue.mark == Mark.INTERIM:
                    partial = engine.hearing(cue.span_s)
                    await ws.send_str(_transcript(partial, cue, request_id, final=False))
                elif cue.mark == Mark.END:
                    await final(cue)
        elif msg.type == WSMsgType.TEXT:
            command = msg.data.strip()
            if command == "finalize":
                if seg.speaking:
                    await final(seg.flush())
                await ws.send_str(json.dumps({"type": "flush_done", "request_id": request_id}))
            elif command == "close":
                if seg.speaking:
                    await final(seg.flush())
                await ws.send_str(json.dumps({"type": "done", "request_id": request_id}))
                await ws.close()
                break
        elif msg.type in (WSMsgType.ERROR, WSMsgType.CLOSE):
            break
    return ws


class _Context:
    def __init__(self) -> None:
        self.queue: asyncio.Queue[str | None] = asyncio.Queue()
        self.cancelled = False
        self.task: asyncio.Task[None] | None = None


async def tts(request: web.Request) -> web.WebSocketResponse:
    engine: Engine = request.app[ENGINE]
    ws = web.WebSocketResponse(heartbeat=None, autoping=True)
    await ws.prepare(request)
    contexts: dict[str, _Context] = {}
    send_lock = asyncio.Lock()

    async def send(payload: dict[str, Any]) -> None:
        async with send_lock:
            await ws.send_str(json.dumps(payload))

    async def run(cid: str, ctx: _Context, first: dict[str, Any]) -> None:
        model = first.get("model_id")
        profile = engine.profile(model)
        rate = int(((first.get("output_format") or {}).get("sample_rate")) or 24000)
        timestamps = bool(first.get("add_timestamps"))
        rng = random.Random()
        offset = 0.0
        while True:
            text = await ctx.queue.get()
            if text is None or ctx.cancelled:
                break
            utt = engine.speak(text, role_for_model(model))

            async def chunk(pcm: bytes) -> None:
                await send(
                    {
                        "type": "chunk",
                        "context_id": cid,
                        "data": base64.b64encode(pcm).decode(),
                        "done": False,
                        "status_code": 206,
                    }
                )

            await paced(engine.pcm(utt, rate), rate, profile, rng, chunk, cancelled=lambda: ctx.cancelled)
            if timestamps and not ctx.cancelled:
                timed = timed_words(text, offset, utt.seconds)
                await send(
                    {
                        "type": "timestamps",
                        "context_id": cid,
                        "status_code": 206,
                        "done": False,
                        "word_timestamps": {
                            "words": [w for w, _, _ in timed],
                            "start": [s for _, s, _ in timed],
                            "end": [e for _, _, e in timed],
                        },
                    }
                )
            offset += utt.seconds
        if not ctx.cancelled:
            await send({"type": "done", "context_id": cid, "done": True, "status_code": 200})
        contexts.pop(cid, None)

    try:
        async for msg in ws:
            if msg.type != WSMsgType.TEXT:
                if msg.type in (WSMsgType.ERROR, WSMsgType.CLOSE):
                    break
                continue
            data = json.loads(msg.data)
            cid = str(data.get("context_id") or "")
            if data.get("cancel"):
                ctx = contexts.get(cid)
                if ctx is not None:
                    ctx.cancelled = True
                    ctx.queue.put_nowait(None)
                continue
            ctx = contexts.get(cid)
            if ctx is None:
                ctx = contexts[cid] = _Context()
                ctx.task = asyncio.create_task(run(cid, ctx, data))
            text = str(data.get("transcript") or "")
            if text.strip():
                ctx.queue.put_nowait(text)
            if data.get("continue") is False:
                ctx.queue.put_nowait(None)
    finally:
        for ctx in list(contexts.values()):
            if ctx.task is not None and not ctx.task.done():
                ctx.task.cancel()
                with contextlib.suppress(BaseException):
                    await ctx.task
    return ws


def add_routes(app: web.Application, prefix: str) -> None:
    app.router.add_get(f"{prefix}/stt/websocket", stt)
    app.router.add_get(f"{prefix}/tts/websocket", tts)
