"""Fake `POST /v1/responses` (OpenAI Responses API).

nva uses Chat Completions, but the backend's own LLM client (LangChain `ChatOpenAI`, `useResponsesApi` on by default)
calls the Responses API, including when it checks a provider's key and base URL. Supported:
- plain text output (a persona line from the corpus);
- structured output, as `text.format` `json_schema` or as a forced function tool: the reply is JSON generated to fit
  the schema (first enum value, "ok" strings, zeros, required keys only);
- `stream: true`, as the standard `response.*` server-sent events.
"""

from __future__ import annotations

import asyncio
import json
import random
import time
import uuid
from typing import Any

from aiohttp import web

from loadlab.corpus import Corpus, Role
from loadlab.providers.profiles import ClientGone, ProviderProfile

MAX_DEPTH = 6


def fit_schema(schema: Any, depth: int = 0) -> Any:
    """A minimal value that validates against a JSON schema (the subset structured outputs use)."""
    if not isinstance(schema, dict) or depth > MAX_DEPTH:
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
        n = int(schema.get("minItems") or 0)
        return [fit_schema(schema.get("items") or {}, depth + 1) for _ in range(n)]
    if kind == "string":
        return "ok"
    if kind in ("integer", "number"):
        return schema.get("minimum", 0)
    if kind == "boolean":
        return True
    return None


def _tokens(text: str) -> int:
    return max(1, len(text) // 4)


def _input_text(value: Any) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        return " ".join(_input_text(v.get("content") if isinstance(v, dict) else v) for v in value)
    if isinstance(value, dict):
        return str(value.get("text") or value.get("content") or "")
    return ""


def plan_output(body: dict[str, Any], corpus: Corpus, rng: random.Random) -> list[dict[str, Any]]:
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
        text = corpus.pick(Role.PERSONA, rng).text
    return [
        {
            "type": "message",
            "id": f"msg_{uuid.uuid4().hex[:24]}",
            "status": "completed",
            "role": "assistant",
            "content": [{"type": "output_text", "text": text, "annotations": []}],
        }
    ]


def _response(
    body: dict[str, Any], output: list[dict[str, Any]], status: str = "completed"
) -> dict[str, Any]:
    out_text = "".join(
        c.get("text", "") for item in output if item["type"] == "message" for c in item["content"]
    ) or "".join(item.get("arguments", "") for item in output)
    inp = _tokens(_input_text(body.get("input")) + _input_text(body.get("instructions")))
    out = _tokens(out_text)
    return {
        "id": f"resp_{uuid.uuid4().hex[:24]}",
        "object": "response",
        "created_at": int(time.time()),
        "status": status,
        "model": str(body.get("model") or "loadlab"),
        "output": output,
        "parallel_tool_calls": True,
        "tool_choice": body.get("tool_choice") or "auto",
        "tools": body.get("tools") or [],
        "usage": {
            "input_tokens": inp,
            "input_tokens_details": {"cached_tokens": 0},
            "output_tokens": out,
            "output_tokens_details": {"reasoning_tokens": 0},
            "total_tokens": inp + out,
        },
    }


async def responses(
    request: web.Request, body: dict[str, Any], profile: ProviderProfile, corpus: Corpus, rng: random.Random
) -> web.StreamResponse:
    output = plan_output(body, corpus, rng)
    await asyncio.sleep(profile.llm_ttft.sample_s(rng))
    final = _response(body, output)
    if not body.get("stream"):
        return web.json_response(final)

    resp = web.StreamResponse(headers={"Content-Type": "text/event-stream", "Cache-Control": "no-cache"})
    try:
        # A client gone before the headers is the client closing, not a server error.
        await resp.prepare(request)
    except ConnectionResetError as exc:
        raise ClientGone(resp) from exc
    seq = 0

    async def event(kind: str, **data: Any) -> None:
        nonlocal seq
        payload = {"type": kind, "sequence_number": seq, **data}
        seq += 1
        await resp.write(f"event: {kind}\ndata: {json.dumps(payload)}\n\n".encode())

    try:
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
    except ConnectionResetError as exc:
        raise ClientGone(resp) from exc
    return resp
