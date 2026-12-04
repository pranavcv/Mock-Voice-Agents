"""Deepgram, as livekit-plugins-deepgram calls it. Each base URL is the full endpoint:
STT `<host>/deepgram/v1/listen`, TTS `<host>/deepgram/v1/speak`.

- `WS /v1/listen`: linear16 audio in (rate from `sample_rate`). Out: `SpeechStarted` (with `vad_events=true`),
  interim `Results` while speech continues, and a final `Results` with `speech_final` once it ends. Handles
  `KeepAlive`, `Finalize` (final now) and `CloseStream` (final, `Metadata`, close).
- `WS /v1/speak`: `Speak` text accumulates until `Flush`, then linear16 audio (rate from `sample_rate`) as binary
  frames and `Flushed`. `Clear` drops what is pending, `Close` closes.
- `POST /v1/speak`: the same audio for `{"text": ...}` in one response.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import random
import uuid

from aiohttp import WSMsgType, web

from loadlab.models.engine import Engine, role_for_model
from loadlab.models.openai_api import ENGINE
from loadlab.models.stream import Cue, Mark, Segmenter, paced, timed_words


def _results(
    text: str, cue: Cue, request_id: str, *, final: bool, endpoint: bool, finalize: bool = False
) -> str:
    timed = timed_words(text, cue.start_s, cue.span_s)
    return json.dumps(
        {
            "type": "Results",
            "channel_index": [0, 1],
            "duration": round(cue.span_s, 3),
            "start": round(cue.start_s, 3),
            "is_final": final,
            "speech_final": endpoint,
            "from_finalize": finalize,
            "channel": {
                "alternatives": [
                    {
                        "transcript": text,
                        "confidence": 0.97,
                        "words": [
                            {
                                "word": w.lower().strip(".,?!"),
                                "punctuated_word": w,
                                "start": s,
                                "end": e,
                                "confidence": 0.97,
                            }
                            for w, s, e in timed
                        ],
                    }
                ]
            },
            "metadata": {
                "request_id": request_id,
                "model_info": {"name": "loadlab", "version": "1", "arch": "mock"},
            },
        }
    )


async def listen(request: web.Request) -> web.WebSocketResponse:
    engine: Engine = request.app[ENGINE]
    profile = engine.profile(request.query.get("model"))
    rate = int(request.query.get("sample_rate", "16000"))
    vad_events = request.query.get("vad_events", "").lower() == "true"
    interim = request.query.get("interim_results", "true").lower() == "true"
    request_id = str(uuid.uuid4())
    ws = web.WebSocketResponse(heartbeat=None, autoping=True)
    await ws.prepare(request)
    seg = Segmenter(rate, profile.stt_endpoint_ms)
    key = request_id

    async def final(cue: Cue, *, finalize: bool = False) -> None:
        text = engine.hear(cue.span_s, key=f"{key}:{cue.start_s}")
        await ws.send_str(
            _results(text, cue, request_id, final=True, endpoint=not finalize, finalize=finalize)
        )

    async for msg in ws:
        if msg.type == WSMsgType.BINARY:
            for cue in seg.feed(msg.data):
                if cue.mark == Mark.START and vad_events:
                    await ws.send_str(
                        json.dumps({"type": "SpeechStarted", "channel": [0], "timestamp": cue.start_s})
                    )
                elif cue.mark == Mark.INTERIM and interim:
                    partial = engine.hearing(cue.span_s)
                    text = partial
                    await ws.send_str(_results(text, cue, request_id, final=False, endpoint=False))
                elif cue.mark == Mark.END:
                    await final(cue)
        elif msg.type == WSMsgType.TEXT:
            kind = json.loads(msg.data).get("type") if msg.data.startswith("{") else None
            if kind == "Finalize" and seg.speaking:
                await final(seg.flush(), finalize=True)
            elif kind == "CloseStream":
                if seg.speaking:
                    await final(seg.flush(), finalize=True)
                await ws.send_str(
                    json.dumps(
                        {
                            "type": "Metadata",
                            "request_id": request_id,
                            "duration": round(seg.elapsed_s, 3),
                            "channels": 1,
                        }
                    )
                )
                await ws.close()
                break
        elif msg.type in (WSMsgType.ERROR, WSMsgType.CLOSE):
            break
    return ws


async def speak_ws(request: web.Request) -> web.WebSocketResponse:
    engine: Engine = request.app[ENGINE]
    model = request.query.get("model")
    profile = engine.profile(model)
    rate = int(request.query.get("sample_rate", "24000"))
    ws = web.WebSocketResponse(heartbeat=None, autoping=True)
    await ws.prepare(request)
    rng = random.Random()
    pending: list[str] = []
    sequence = 0
    sending: asyncio.Task[None] | None = None
    cleared = False

    async def synth(text: str, seq: int) -> None:
        if text.strip():
            utt = engine.speak(text, role_for_model(model))
            await paced(engine.pcm(utt, rate), rate, profile, rng, ws.send_bytes, cancelled=lambda: cleared)
        if not cleared:
            await ws.send_str(json.dumps({"type": "Flushed", "sequence_id": seq}))

    try:
        async for msg in ws:
            if msg.type != WSMsgType.TEXT:
                if msg.type in (WSMsgType.ERROR, WSMsgType.CLOSE):
                    break
                continue
            data = json.loads(msg.data)
            kind = data.get("type")
            if kind == "Speak":
                pending.append(str(data.get("text") or ""))
            elif kind == "Flush":
                if sending is not None:
                    await sending  # one segment at a time, in order, as Deepgram plays them
                cleared = False
                text, pending = "".join(pending), []
                sending = asyncio.create_task(synth(text, sequence))
                sequence += 1
            elif kind == "Clear":
                cleared, pending = True, []
                await ws.send_str(json.dumps({"type": "Cleared", "sequence_id": sequence}))
            elif kind == "Close":
                if sending is not None:
                    await sending
                await ws.close()
                break
    finally:
        if sending is not None and not sending.done():
            sending.cancel()
            with contextlib.suppress(BaseException):
                await sending
    return ws


async def speak_http(request: web.Request) -> web.StreamResponse:
    engine: Engine = request.app[ENGINE]
    model = request.query.get("model")
    profile = engine.profile(model)
    rate = int(request.query.get("sample_rate", "24000"))
    try:
        body = await request.json()
    except ValueError:
        return web.json_response({"err_msg": "body must be JSON"}, status=400)
    utt = engine.speak(str(body.get("text") or ""), role_for_model(model))
    resp = web.StreamResponse(headers={"Content-Type": "audio/l16"})
    await resp.prepare(request)
    await paced(engine.pcm(utt, rate), rate, profile, random.Random(), resp.write)
    await resp.write_eof()
    return resp


def add_routes(app: web.Application, prefix: str) -> None:
    app.router.add_get(f"{prefix}/v1/listen", listen)
    app.router.add_get(f"{prefix}/v1/speak", speak_ws)
    app.router.add_post(f"{prefix}/v1/speak", speak_http)
