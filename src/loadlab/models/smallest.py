"""Smallest AI (Waves), as livekit-plugins-smallestai calls it. Base URL: `<host>/smallest/waves/v1`.

- `WS /stt/live` (Pulse): linear16 audio in (rate from `sample_rate`). Out: `speech_started` / `speech_ended`
  (with `vad_events=true`), interim transcripts while speech continues and a final one with `speech_final` when it
  ends. `{"type": "finalize"}` answers a final (`from_finalize`), `{"type": "close_stream"}` a final with `is_last`
  and closes, `{"type": "keepalive"}` a `pong`.
- `WS /tts/live` (Lightning, continuations): text fragments under a `context_id` accumulate until
  `continue: false`, then `{"status": "chunk", "data": {"audio": <base64 PCM>}}` frames at `sample_rate` and
  `{"status": "complete"}`. `cancel_request` stops it. The client takes a pause after the last chunk as the end.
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


def _transcript(text: str, cue: Cue, session_id: str, *, final: bool, **flags: bool) -> str:
    timed = timed_words(text, cue.start_s, cue.span_s)
    return json.dumps(
        {
            "session_id": session_id,
            "transcript": text,
            "transcription": text,
            "is_final": final,
            "language": "en",
            "words": [{"word": w, "start": s, "end": e, "confidence": 0.97} for w, s, e in timed],
            **flags,
        }
    )


async def stt(request: web.Request) -> web.WebSocketResponse:
    engine: Engine = request.app[ENGINE]
    profile = engine.profile(request.query.get("model"))
    rate = int(request.query.get("sample_rate", "16000"))
    vad_events = request.query.get("vad_events", "").lower() == "true"
    session_id = str(uuid.uuid4())
    ws = web.WebSocketResponse(heartbeat=None, autoping=True)
    await ws.prepare(request)
    seg = Segmenter(rate, profile.stt_endpoint_ms)

    async def final(cue: Cue, **flags: bool) -> None:
        text = engine.hear(cue.span_s, key=f"{session_id}:{cue.start_s}")
        await ws.send_str(_transcript(text, cue, session_id, final=True, **flags))

    async for msg in ws:
        if msg.type == WSMsgType.BINARY:
            for cue in seg.feed(msg.data):
                if cue.mark == Mark.START and vad_events:
                    await ws.send_str(json.dumps({"type": "speech_started"}))
                elif cue.mark == Mark.INTERIM:
                    partial = engine.hearing(cue.span_s)
                    text = partial
                    await ws.send_str(_transcript(text, cue, session_id, final=False))
                elif cue.mark == Mark.END:
                    await final(cue, speech_final=True)
                    if vad_events:
                        await ws.send_str(json.dumps({"type": "speech_ended"}))
        elif msg.type == WSMsgType.TEXT:
            kind = json.loads(msg.data).get("type") if msg.data.startswith("{") else None
            if kind == "finalize":
                await final(seg.flush(), from_finalize=True)
            elif kind == "close_stream":
                await final(seg.flush(), is_last=True)
                await ws.close()
                break
            elif kind == "keepalive":
                await ws.send_str(json.dumps({"type": "pong"}))
        elif msg.type in (WSMsgType.ERROR, WSMsgType.CLOSE):
            break
    return ws


async def tts(request: web.Request) -> web.WebSocketResponse:
    engine: Engine = request.app[ENGINE]
    ws = web.WebSocketResponse(heartbeat=None, autoping=True)
    await ws.prepare(request)
    texts: dict[str, list[str]] = {}
    cancelled: set[str] = set()
    tasks: set[asyncio.Task[None]] = set()
    send_lock = asyncio.Lock()

    async def send(payload: dict[str, Any]) -> None:
        async with send_lock:
            await ws.send_str(json.dumps(payload))

    async def synth(cid: str, text: str, first: dict[str, Any]) -> None:
        model = first.get("model")
        profile = engine.profile(model)
        rate = int(first.get("sample_rate") or 24000)
        utt = engine.speak(text, role_for_model(model))

        async def chunk(pcm: bytes) -> None:
            await send({"status": "chunk", "data": {"audio": base64.b64encode(pcm).decode()}})

        await paced(
            engine.pcm(utt, rate), rate, profile, random.Random(), chunk, cancelled=lambda: cid in cancelled
        )
        if cid not in cancelled:
            await send({"status": "complete", "message": "All chunks sent", "done": True})

    try:
        async for msg in ws:
            if msg.type != WSMsgType.TEXT:
                if msg.type in (WSMsgType.ERROR, WSMsgType.CLOSE):
                    break
                continue
            data = json.loads(msg.data)
            cid = str(data.get("context_id") or "")
            if data.get("cancel_request"):
                cancelled.add(cid)
                texts.pop(cid, None)
                continue
            texts.setdefault(cid, []).append(str(data.get("text") or ""))
            if data.get("continue") is False or (not data.get("continue") and "continue" not in data):
                text = "".join(texts.pop(cid, []))
                if text.strip():
                    task = asyncio.create_task(synth(cid, text, data))
                    tasks.add(task)
                    task.add_done_callback(tasks.discard)
    finally:
        for task in list(tasks):
            task.cancel()
            with contextlib.suppress(BaseException):
                await task
    return ws


def add_routes(app: web.Application, prefix: str) -> None:
    app.router.add_get(f"{prefix}/stt/live", stt)
    app.router.add_get(f"{prefix}/tts/live", tts)
