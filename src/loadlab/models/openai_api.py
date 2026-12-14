"""OpenAI, as the openai SDK and livekit-plugins-openai call it. Base URL: `<host>/openai/v1`.

- `POST /chat/completions`: streamed (SSE) or not; the `end_call` tool call when the engine decides to hang up.
- `POST /responses`: the Responses API the control plane's own LLM client uses (and probes a credential with):
  plain text, structured output fitted to its schema, a forced function tool, streamed or not.
- `POST /audio/speech`: recorded speech as MP3 (default), raw PCM (24 kHz) or WAV; raw bytes or the SSE
  `speech.audio.delta` events gpt-4o-mini-tts streams.
- `POST /audio/transcriptions`: what was said in the uploaded audio; `json`, `text` or `verbose_json`.
- `GET /models`.
"""

from __future__ import annotations

import asyncio
import base64
import json
import random
import time
import uuid
from typing import Any

from aiohttp import web

from loadlab.audio import wav_bytes, wav_duration_s
from loadlab.corpus import MP3_RATE
from loadlab.models.engine import (
    END_CALL,
    Engine,
    content_text,
    prompt_tokens,
    request_rng,
    role_for_model,
    words,
)

ENGINE = web.AppKey("engine", Engine)
CONTENT_TYPES = {"mp3": "audio/mpeg", "pcm": "audio/pcm", "wav": "audio/wav"}
MAX_SCHEMA_DEPTH = 6


def error(status: int, message: str) -> web.Response:
    return web.json_response(
        {"error": {"message": message, "type": "invalid_request_error", "code": status}}, status=status
    )


async def _json(request: web.Request) -> dict[str, Any] | None:
    try:
        body = await request.json()
    except ValueError:
        return None
    return body if isinstance(body, dict) else None


def _sse(payload: dict[str, Any]) -> bytes:
    return b"data: " + json.dumps(payload, separators=(",", ":")).encode() + b"\n\n"


# --- chat completions ---------------------------------------------------------------------------------------


def _tool_call(call_id: str, arguments: str) -> dict[str, Any]:
    return {"id": call_id, "type": "function", "function": {"name": END_CALL, "arguments": arguments}}


async def chat_completions(request: web.Request) -> web.StreamResponse:
    body = await _json(request)
    if body is None:
        return error(400, "body must be a JSON object")
    engine = request.app[ENGINE]
    profile = engine.profile(body.get("model"))
    rng = request_rng(body)
    reply = engine.reply(body, rng)
    model = str(body.get("model") or "loadlab")
    base = {"id": f"chatcmpl-{uuid.uuid4().hex[:24]}", "created": int(time.time()), "model": model}
    tokens = words(reply.text)
    usage = {
        "prompt_tokens": prompt_tokens(body.get("messages") or []),
        "completion_tokens": len(tokens) + (20 if reply.end_call else 0),
    }
    usage["total_tokens"] = usage["prompt_tokens"] + usage["completion_tokens"]
    call_id = f"call_{uuid.uuid4().hex[:24]}"
    finish = "tool_calls" if reply.end_call else "stop"

    await asyncio.sleep(profile.llm_ttft.sample_s(rng))
    tps = rng.uniform(*profile.llm_tokens_per_s)
    if not body.get("stream"):
        await asyncio.sleep(len(tokens) / tps)
        message: dict[str, Any] = {"role": "assistant", "content": reply.text or None}
        if reply.end_call:
            message["tool_calls"] = [_tool_call(call_id, json.dumps(reply.end_call))]
        return web.json_response(
            {
                **base,
                "object": "chat.completion",
                "choices": [{"index": 0, "message": message, "finish_reason": finish}],
                "usage": usage,
            }
        )

    resp = web.StreamResponse(headers={"Content-Type": "text/event-stream", "Cache-Control": "no-cache"})
    chunk_base = {**base, "object": "chat.completion.chunk"}
    try:
        await resp.prepare(request)

        async def chunk(delta: dict[str, Any], finish_reason: str | None = None) -> None:
            await resp.write(
                _sse(
                    {**chunk_base, "choices": [{"index": 0, "delta": delta, "finish_reason": finish_reason}]}
                )
            )

        await chunk({"role": "assistant", "content": ""})
        for token in tokens:
            await chunk({"content": token})
            await asyncio.sleep(1.0 / tps)
        if reply.end_call:
            await chunk({"tool_calls": [{**_tool_call(call_id, ""), "index": 0}]})
            await chunk({"tool_calls": [{"index": 0, "function": {"arguments": json.dumps(reply.end_call)}}]})
        await chunk({}, finish)
        options = body.get("stream_options") or {}
        if isinstance(options, dict) and options.get("include_usage"):
            await resp.write(_sse({**chunk_base, "choices": [], "usage": usage}))
        await resp.write(b"data: [DONE]\n\n")
        await resp.write_eof()
    except ConnectionResetError:
        pass  # the client left mid-answer (cut off or hung up): normal, not an error
    return resp


# --- responses API ------------------------------------------------------------------------------------------


def fit_schema(schema: Any, depth: int = 0) -> Any:
    """A minimal value that validates against a JSON schema (the subset structured outputs use)."""
    if not isinstance(schema, dict) or depth > MAX_SCHEMA_DEPTH:
        return None
    if "const" in schema:
        return schema["const"]
    if schema.get("enum"):
        return schema["enum"][0]
    for key in ("anyOf", "oneOf", "allOf"):
        if schema.get(key):
            options = [s for s in schema[key] if isinstance(s, dict) and s.get("type") != "null"] or schema[
                key
            ]
            return fit_schema(options[0], depth + 1)
    kind = schema.get("type")
    if isinstance(kind, list):
        kind = next((k for k in kind if k != "null"), kind[0] if kind else None)
    if kind == "object" or "properties" in schema:
        props = schema.get("properties") or {}
        required = schema.get("required") or list(props)
        return {name: fit_schema(props.get(name, {}), depth + 1) for name in required}
    if kind == "array":
        return [
            fit_schema(schema.get("items") or {}, depth + 1) for _ in range(int(schema.get("minItems") or 0))
        ]
    if kind == "string":
        return "ok"
    if kind in ("integer", "number"):
        return schema.get("minimum", 0)
    if kind == "boolean":
        return True
    return None


def _input_text(value: Any) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        return " ".join(_input_text(v.get("content") if isinstance(v, dict) else v) for v in value)
    if isinstance(value, dict):
        return str(value.get("text") or value.get("content") or "")
    return ""


def _responses_output(body: dict[str, Any], engine: Engine, rng: random.Random) -> list[dict[str, Any]]:
    fmt = ((body.get("text") or {}).get("format") or {}) if isinstance(body.get("text"), dict) else {}
    tools = [t for t in body.get("tools") or [] if isinstance(t, dict) and t.get("type") == "function"]
    choice = body.get("tool_choice")
    forced = None
    if isinstance(choice, dict) and choice.get("name"):
        forced = next((t for t in tools if t.get("name") == choice["name"]), None)
    elif choice == "required" and tools:
        forced = tools[0]
    if forced is not None:
        return [
            {
                "type": "function_call",
                "id": f"fc_{uuid.uuid4().hex[:24]}",
                "call_id": f"call_{uuid.uuid4().hex[:24]}",
                "name": forced["name"],
                "arguments": json.dumps(fit_schema(forced.get("parameters") or {})),
                "status": "completed",
            }
        ]
    if fmt.get("type") == "json_schema":
        text = json.dumps(fit_schema(fmt.get("schema") or {}))
    elif fmt.get("type") == "json_object":
        text = "{}"
    else:
        text = engine.reply({"model": body.get("model")}, rng, tools=[]).text
    return [
        {
            "type": "message",
            "id": f"msg_{uuid.uuid4().hex[:24]}",
            "status": "completed",
            "role": "assistant",
            "content": [{"type": "output_text", "text": text, "annotations": []}],
        }
    ]


def _response_object(body: dict[str, Any], output: list[dict[str, Any]]) -> dict[str, Any]:
    out_text = "".join(
        c.get("text", "") for item in output if item["type"] == "message" for c in item["content"]
    ) or "".join(item.get("arguments", "") for item in output)
    inp = max(1, len(_input_text(body.get("input")) + _input_text(body.get("instructions"))) // 4)
    out = max(1, len(out_text) // 4)
    return {
        "id": f"resp_{uuid.uuid4().hex[:24]}",
        "object": "response",
        "created_at": int(time.time()),
        "status": "completed",
        "model": str(body.get("model") or "loadlab"),
        "output": output,
        "parallel_tool_calls": True,
        "tool_choice": body.get("tool_choice") or "auto",
        "tools": body.get("tools") or [],
        "usage": {
            "input_tokens": inp,
            # livekit-agents reads cache_write_tokens into a required int: omit it and the persona's turn dies.
            "input_tokens_details": {"cached_tokens": 0, "cache_write_tokens": 0},
            "output_tokens": out,
            "output_tokens_details": {"reasoning_tokens": 0},
            "total_tokens": inp + out,
        },
    }


async def responses_api(request: web.Request) -> web.StreamResponse:
    body = await _json(request)
    if body is None:
        return error(400, "body must be a JSON object")
    engine = request.app[ENGINE]
    profile = engine.profile(body.get("model"))
    rng = request_rng(body)
    output = _responses_output(body, engine, rng)
    await asyncio.sleep(profile.llm_ttft.sample_s(rng))
    final = _response_object(body, output)
    if not body.get("stream"):
        return web.json_response(final)

    resp = web.StreamResponse(headers={"Content-Type": "text/event-stream", "Cache-Control": "no-cache"})
    seq = 0

    async def event(kind: str, **data: Any) -> None:
        nonlocal seq
        payload = {"type": kind, "sequence_number": seq, **data}
        seq += 1
        await resp.write(f"event: {kind}\ndata: {json.dumps(payload)}\n\n".encode())

    try:
        await resp.prepare(request)
        await event("response.created", response={**final, "status": "in_progress", "output": []})
        for index, item in enumerate(output):
            await event(
                "response.output_item.added", output_index=index, item={**item, "status": "in_progress"}
            )
            if item["type"] == "message":
                text = item["content"][0]["text"]
                for word in text.split(" "):
                    await event(
                        "response.output_text.delta",
                        item_id=item["id"],
                        output_index=index,
                        content_index=0,
                        delta=word + " ",
                    )
                    await asyncio.sleep(1.0 / rng.uniform(*profile.llm_tokens_per_s))
                await event(
                    "response.output_text.done",
                    item_id=item["id"],
                    output_index=index,
                    content_index=0,
                    text=text,
                )
            else:
                await event(
                    "response.function_call_arguments.done",
                    item_id=item["id"],
                    output_index=index,
                    arguments=item["arguments"],
                )
            await event("response.output_item.done", output_index=index, item=item)
        await event("response.completed", response=final)
        await resp.write_eof()
    except ConnectionResetError:
        pass  # the client left mid-answer (cut off or hung up): normal, not an error
    return resp


# --- speech -------------------------------------------------------------------------------------------------


async def audio_speech(request: web.Request) -> web.StreamResponse:
    body = await _json(request)
    if body is None:
        return error(400, "body must be a JSON object")
    engine = request.app[ENGINE]
    profile = engine.profile(body.get("model"))
    rng = random.Random()
    text = str(body.get("input") or "")
    fmt = str(body.get("response_format") or "mp3")
    if fmt not in CONTENT_TYPES:
        return error(400, f"response_format {fmt!r} is not supported by loadlab (mp3, pcm, wav)")
    utt = engine.speak(text, role_for_model(body.get("model")))
    if fmt == "mp3":
        audio = engine.mp3(utt)
    else:
        pcm = engine.pcm(utt, MP3_RATE)
        audio = wav_bytes(pcm, MP3_RATE) if fmt == "wav" else pcm
    await asyncio.sleep(profile.tts_ttfb.sample_s(rng))

    seconds = max(utt.seconds, 1e-3)
    size = max(64, int(len(audio) / seconds * profile.tts_chunk_ms / 1000.0))
    interval = profile.tts_chunk_ms / 1000.0 / profile.tts_speed_x
    sse = body.get("stream_format") == "sse"
    resp = web.StreamResponse(headers={"Content-Type": "text/event-stream" if sse else CONTENT_TYPES[fmt]})
    try:
        await resp.prepare(request)
        for i in range(0, len(audio), size):
            part = audio[i : i + size]
            if sse:
                await resp.write(
                    _sse({"type": "speech.audio.delta", "audio": base64.b64encode(part).decode()})
                )
            else:
                await resp.write(part)
            await asyncio.sleep(interval)
        if sse:
            tokens = max(1, len(text) // 4)
            out = int(seconds * 20)
            await resp.write(
                _sse(
                    {
                        "type": "speech.audio.done",
                        "usage": {"input_tokens": tokens, "output_tokens": out, "total_tokens": tokens + out},
                    }
                )
            )
        await resp.write_eof()
    except ConnectionResetError:
        pass  # the client left mid-answer (cut off or hung up): normal, not an error
    return resp


async def audio_transcriptions(request: web.Request) -> web.Response:
    form = await request.post()
    engine = request.app[ENGINE]
    profile = engine.profile(form.get("model"))
    upload = form.get("file")
    file = getattr(upload, "file", None)
    if file is not None:
        data = file.read()
    elif isinstance(upload, str):
        data = upload.encode()
    else:
        data = b""
    seconds = wav_duration_s(data)
    if seconds is None:
        seconds = len(data) / 32000.0  # not a WAV: assume 16 kHz s16le
    rng = random.Random()
    await asyncio.sleep(profile.stt_base.sample_s(rng) + seconds * profile.stt_per_audio_s_ms / 1000.0)
    text = engine.hear(seconds, key=str(len(data)))
    fmt = str(form.get("response_format") or "json")
    if fmt == "text":
        return web.Response(text=text)
    if fmt == "verbose_json":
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


async def models(request: web.Request) -> web.Response:
    book = request.app[ENGINE].book
    names = sorted(
        {*book.models, *book.profiles, "gpt-4o-mini", "whisper-1", "gpt-4o-mini-tts", "loadlab-agent"}
    )
    return web.json_response(
        {"object": "list", "data": [{"id": n, "object": "model", "owned_by": "loadlab"} for n in names]}
    )


def add_routes(app: web.Application, prefix: str) -> None:
    app.router.add_post(f"{prefix}/chat/completions", chat_completions)
    app.router.add_post(f"{prefix}/responses", responses_api)
    app.router.add_post(f"{prefix}/audio/speech", audio_speech)
    app.router.add_post(f"{prefix}/audio/transcriptions", audio_transcriptions)
    app.router.add_get(f"{prefix}/models", models)


__all__ = ["ENGINE", "add_routes", "content_text", "error", "fit_schema"]
