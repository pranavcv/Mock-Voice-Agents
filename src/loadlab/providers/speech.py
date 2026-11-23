"""Fake `POST /v1/audio/speech` (TTS) and `POST /v1/audio/transcriptions` (STT).

TTS returns recorded speech, not a tone: nva's Silero VAD runs on what the bridge plays back to the AUT side, and the
mock AUT's VAD runs on what the persona says, so both need real speech. The clip is the one whose transcript matches
the text exactly (the fake LLM picks its replies from the same corpus) or, for a sentence nva split off a longer
reply, a clip of about the length that text takes to say, so audio length tracks text length. Formats follow what nva
asks for: MP3 by default (nva decodes it, which is real nva CPU), raw PCM or WAV, streamed either as bytes or as
OpenAI's SSE `speech.audio.delta` events (what gpt-4o-mini-tts uses), at `tts_speed_x` times real time.

STT returns the text of an AUT clip about as long as the uploaded audio, after a delay that grows with it.
"""

from __future__ import annotations

import asyncio
import base64
import json
import random
from typing import Any

from aiohttp import web

from loadlab.audio import wav_bytes, wav_duration_s
from loadlab.corpus import MP3_KEY, MP3_RATE, Corpus, Role, estimate_speech_s, pcm_key, stable_index
from loadlab.metrics import PROV_STT_AUDIO, PROV_TTS_AUDIO
from loadlab.providers.profiles import ClientGone, ProviderProfile

CONTENT_TYPES = {"mp3": "audio/mpeg", "pcm": "audio/pcm", "wav": "audio/wav"}
MIN_STT_AUDIO_S = 0.25


class UnsupportedFormat(ValueError):
    pass


def tts_audio(corpus: Corpus, text: str, response_format: str) -> tuple[bytes, float]:
    """(audio bytes in `response_format`, seconds of speech)."""
    if response_format not in CONTENT_TYPES:
        raise UnsupportedFormat(response_format)
    clip = corpus.by_text(Role.PERSONA, text) or corpus.nearest_duration(
        Role.PERSONA, estimate_speech_s(text), key=text
    )
    if response_format == "mp3":
        return corpus.audio(clip, MP3_KEY), clip.duration_s
    pcm = corpus.audio(clip, pcm_key(MP3_RATE))
    return (wav_bytes(pcm, MP3_RATE) if response_format == "wav" else pcm), clip.duration_s


async def speech(
    request: web.Request, body: dict[str, Any], profile: ProviderProfile, corpus: Corpus, rng: random.Random
) -> web.StreamResponse:
    text = str(body.get("input") or "")
    response_format = str(body.get("response_format") or "mp3")
    try:
        audio, seconds = tts_audio(corpus, text, response_format)
    except UnsupportedFormat:
        return web.json_response(
            {
                "error": {
                    "message": "response_format not supported by loadlab",
                    "type": "invalid_request_error",
                }
            },
            status=400,
        )
    PROV_TTS_AUDIO.inc(seconds)
    await asyncio.sleep(profile.tts_ttfb.sample_s(rng))

    bytes_per_s = len(audio) / max(seconds, 1e-3)
    chunk = max(64, int(bytes_per_s * profile.tts_chunk_ms / 1000.0))
    interval = profile.tts_chunk_ms / 1000.0 / profile.tts_speed_x
    sse = body.get("stream_format") == "sse"
    resp = web.StreamResponse(
        headers={"Content-Type": "text/event-stream" if sse else CONTENT_TYPES[response_format]}
    )
    try:
        # Inside the try: a client that leaves before the headers go out (nva cancelling TTS as the call ends)
        # fails right here, and that is the client closing, not a server error.
        await resp.prepare(request)
        for i in range(0, len(audio), chunk):
            part = audio[i : i + chunk]
            if sse:
                event = {"type": "speech.audio.delta", "audio": base64.b64encode(part).decode()}
                await resp.write(b"data: " + json.dumps(event).encode() + b"\n\n")
            else:
                await resp.write(part)
            await asyncio.sleep(interval)
        if sse:
            tokens = max(1, len(text) // 4)
            done = {
                "type": "speech.audio.done",
                "usage": {
                    "input_tokens": tokens,
                    "output_tokens": int(seconds * 20),
                    "total_tokens": tokens + int(seconds * 20),
                },
            }
            await resp.write(b"data: " + json.dumps(done).encode() + b"\n\n")
        await resp.write_eof()
    except ConnectionResetError as exc:
        raise ClientGone(resp) from exc
    return resp


def stt_text(corpus: Corpus, seconds: float, key: str) -> str:
    if seconds < MIN_STT_AUDIO_S:
        return ""
    return corpus.nearest_duration(Role.AUT, seconds, key=key).text


async def transcriptions(
    request: web.Request, profile: ProviderProfile, corpus: Corpus, rng: random.Random, form: Any
) -> web.Response:
    upload = form.get("file")
    data = (
        upload.file.read()
        if hasattr(upload, "file")
        else (upload.encode() if isinstance(upload, str) else b"")
    )
    seconds = wav_duration_s(data)
    if seconds is None:
        seconds = len(data) / 32000.0  # assume 16 kHz s16le
    PROV_STT_AUDIO.inc(seconds)
    await asyncio.sleep(profile.stt_base.sample_s(rng) + seconds * profile.stt_per_audio_s_ms / 1000.0)
    text = stt_text(corpus, seconds, key=f"{len(data)}:{stable_index(str(len(data)), 1000)}")

    response_format = str(form.get("response_format") or "json")
    if response_format == "text":
        return web.Response(text=text)
    if response_format == "verbose_json":
        return web.json_response(
            {
                "task": "transcribe",
                "language": "english",
                "duration": round(seconds, 3),
                "text": text,
                "segments": [],
            }
        )
    return web.json_response({"text": text})
