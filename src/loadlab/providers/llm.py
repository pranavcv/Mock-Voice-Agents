"""Fake `POST /v1/chat/completions`: the persona's "brain".

Stateless: everything it needs is in the request. The persona's turn count is the number of assistant messages in
`messages`, which is how it decides to end the call: after `end_call_after_turns` persona turns, each reply ends the
call with probability `end_call_p` by calling nva's `end_call(outcome, goal_achieved)` tool. That exercises nva's real
goal-reached / goal-not-reached path instead of ending every call on max turns or max duration. nva refuses
`end_call` before the persona has spoken (call/agent.py), so it is never emitted then.

The reply text is a random persona line from the corpus, so the fake TTS finds the matching recorded audio for it.
Randomness is seeded from the request, so the same conversation state gets the same answer.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import random
import time
import uuid
from typing import Any

from aiohttp import web

from loadlab.corpus import Corpus, Role
from loadlab.metrics import PROV_END_CALLS
from loadlab.providers.profiles import ClientGone, ProviderProfile

END_CALL = "end_call"
GOODBYES = (
    "Okay, thank you. Bye.",
    "Alright, thanks for your help. Goodbye.",
    "Fine, I'll leave it there. Bye.",
)
OUTCOMES = {
    True: "The caller explained the request and the agent resolved it, so the caller ended the call satisfied.",
    False: "The caller explained the request but the agent could not resolve it, so the caller ended the call.",
}


def request_rng(body: dict[str, Any]) -> random.Random:
    digest = hashlib.blake2b(
        json.dumps([body.get("model"), body.get("messages")], sort_keys=True, default=str).encode(),
        digest_size=8,
    ).digest()
    return random.Random(int.from_bytes(digest, "big"))


def _content_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return " ".join(str(part.get("text", "")) for part in content if isinstance(part, dict))
    return ""


def persona_turns(messages: list[dict[str, Any]]) -> int:
    return sum(
        1 for m in messages if m.get("role") == "assistant" and _content_text(m.get("content")).strip()
    )


def tool_names(body: dict[str, Any]) -> set[str]:
    names = set()
    for tool in body.get("tools") or []:
        fn = tool.get("function") if isinstance(tool, dict) else None
        if isinstance(fn, dict) and isinstance(fn.get("name"), str):
            names.add(fn["name"])
    return names


def prompt_tokens(messages: list[dict[str, Any]]) -> int:
    return max(1, sum(len(_content_text(m.get("content"))) for m in messages) // 4)


class Plan:
    """What one completion will say: text, and maybe an end_call."""

    def __init__(self, text: str, end_call: dict[str, Any] | None) -> None:
        self.text = text
        self.end_call = end_call


def plan_reply(body: dict[str, Any], profile: ProviderProfile, corpus: Corpus, rng: random.Random) -> Plan:
    messages = [m for m in body.get("messages") or [] if isinstance(m, dict)]
    last = messages[-1] if messages else {}
    if last.get("role") == "tool" and "call ended" in _content_text(last.get("content")).lower():
        return Plan("", None)  # end_call accepted; nothing more to say
    turns = persona_turns(messages)
    if (
        END_CALL in tool_names(body)
        and turns >= profile.end_call_after_turns
        and rng.random() < profile.end_call_p
    ):
        goal = rng.random() < profile.goal_achieved_p
        PROV_END_CALLS.labels("reached" if goal else "not_reached").inc()
        return Plan(rng.choice(GOODBYES), {"outcome": OUTCOMES[goal], "goal_achieved": goal})
    return Plan(corpus.pick(Role.PERSONA, rng, profile.reply_buckets).text, None)


def _tokens(text: str) -> list[str]:
    words = text.split(" ")
    return [w + (" " if i < len(words) - 1 else "") for i, w in enumerate(words) if w]


async def complete(
    request: web.Request, body: dict[str, Any], profile: ProviderProfile, corpus: Corpus
) -> web.StreamResponse:
    rng = request_rng(body)
    plan = plan_reply(body, profile, corpus, rng)
    model = str(body.get("model") or "loadlab")
    cid = f"chatcmpl-{uuid.uuid4().hex[:24]}"
    created = int(time.time())
    tokens = _tokens(plan.text)
    usage = {
        "prompt_tokens": prompt_tokens(body.get("messages") or []),
        "completion_tokens": len(tokens) + (20 if plan.end_call else 0),
    }
    usage["total_tokens"] = usage["prompt_tokens"] + usage["completion_tokens"]
    tool_call_id = f"call_{uuid.uuid4().hex[:24]}"
    finish = "tool_calls" if plan.end_call else "stop"

    await asyncio.sleep(profile.llm_ttft.sample_s(rng))
    tps = rng.uniform(*profile.llm_tokens_per_s)

    if not body.get("stream"):
        await asyncio.sleep(len(tokens) / tps)
        message: dict[str, Any] = {"role": "assistant", "content": plan.text or None}
        if plan.end_call:
            message["tool_calls"] = [_tool_call(tool_call_id, json.dumps(plan.end_call))]
        return web.json_response(
            {
                "id": cid,
                "object": "chat.completion",
                "created": created,
                "model": model,
                "choices": [{"index": 0, "message": message, "finish_reason": finish}],
                "usage": usage,
            }
        )

    resp = web.StreamResponse(headers={"Content-Type": "text/event-stream", "Cache-Control": "no-cache"})
    try:
        # Inside the try: a client gone before the headers is the client closing, not a server error.
        await resp.prepare(request)
        base = {"id": cid, "object": "chat.completion.chunk", "created": created, "model": model}

        async def chunk(delta: dict[str, Any], finish_reason: str | None = None) -> None:
            payload = {**base, "choices": [{"index": 0, "delta": delta, "finish_reason": finish_reason}]}
            await resp.write(b"data: " + json.dumps(payload, separators=(",", ":")).encode() + b"\n\n")

        await chunk({"role": "assistant", "content": ""})
        for token in tokens:
            await chunk({"content": token})
            await asyncio.sleep(1.0 / tps)
        if plan.end_call:
            await chunk({"tool_calls": [{**_tool_call(tool_call_id, ""), "index": 0}]})
            await chunk({"tool_calls": [{"index": 0, "function": {"arguments": json.dumps(plan.end_call)}}]})
        await chunk({}, finish)
        stream_options = body.get("stream_options") or {}
        if isinstance(stream_options, dict) and stream_options.get("include_usage"):
            payload = {**base, "choices": [], "usage": usage}
            await resp.write(b"data: " + json.dumps(payload, separators=(",", ":")).encode() + b"\n\n")
        await resp.write(b"data: [DONE]\n\n")
        await resp.write_eof()
    except ConnectionResetError as exc:
        raise ClientGone(resp) from exc
    return resp


def _tool_call(call_id: str, arguments: str) -> dict[str, Any]:
    return {"id": call_id, "type": "function", "function": {"name": END_CALL, "arguments": arguments}}
