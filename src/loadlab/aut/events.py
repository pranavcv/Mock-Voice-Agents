"""JSON events the mock AUT sends, in the bridge's standard vocabulary (docs/websocket-protocol.md).

How many it sends depends on the profile's `EventLevel`: every event the bridge sends on becomes a LiveKit text
stream in the room that nva parses, so event volume is a load dimension of its own. Each builder below returns
exactly what goes on the wire; `tests/test_contract.py` validates every one of them against the bridge's
`STANDARD_PAYLOADS` models, so a contract change in the bridge breaks this repo's tests.
"""

from __future__ import annotations

import json
import random
import time
from collections.abc import Awaitable, Callable
from typing import Any

from loadlab.aut.profiles import EventLevel
from loadlab.metrics import AUT_EVENTS

Event = dict[str, Any]
SendText = Callable[[str], Awaitable[None]]

_LEVEL_RANK = {EventLevel.NONE: 0, EventLevel.MINIMAL: 1, EventLevel.REALISTIC: 2, EventLevel.FIREHOSE: 3}

TOOLS = (
    ("lookup_order", {"orderId": "A-1042"}, {"status": "shipped", "eta": "Thursday"}),
    ("check_availability", {"date": "2026-12-03", "people": 2}, {"slots": ["18:30", "19:00"]}),
    ("get_account", {"phone": "+15550100"}, {"tier": "gold", "balance": 42.5}),
    ("transfer_policy", {"topic": "refund"}, {"allowed": True}),
)


def now_ms() -> int:
    return int(time.time() * 1000)


# --- builders (pure) ------------------------------------------------------------------------------------------


def call_started(session_id: str, sample_rate: int) -> Event:
    return {
        "type": "call.started",
        "platformSessionId": session_id,
        "sampleRate": sample_rate,
        "at": now_ms(),
    }


def call_ended(reason: str, raw_reason: str) -> Event:
    return {"type": "call.ended", "reason": reason, "rawReason": raw_reason, "at": now_ms()}


def agent_state(state: str) -> Event:
    return {"type": "agent.state", "state": state, "at": now_ms()}


def user_state(state: str) -> Event:
    return {"type": "user.state", "state": state, "at": now_ms()}


def speech(started: bool, role: str, turn: int) -> Event:
    return {
        "type": "speech.started" if started else "speech.stopped",
        "role": role,
        "turn": turn,
        "at": now_ms(),
    }


def speech_interrupted(turn_id: str) -> Event:
    return {"type": "speech.interrupted", "turnId": turn_id, "at": now_ms()}


def transcript_final(role: str, text: str, segment_id: str, *, interrupted: bool = False) -> Event:
    event: Event = {
        "type": "transcript.final",
        "role": role,
        "text": text,
        "segmentId": segment_id,
        "at": now_ms(),
    }
    if role == "user":
        event["confidence"] = 0.93
    if interrupted:
        event["interrupted"] = True
    return event


def transcript_partial(role: str, text: str, segment_id: str) -> Event:
    return {"type": "transcript.partial", "role": role, "text": text, "segmentId": segment_id, "at": now_ms()}


def llm_output(token: str, turn_id: str) -> Event:
    return {"type": "llm.output", "output": token, "turnId": turn_id}


def tts_input(text: str) -> Event:
    return {"type": "tts.input", "text": text}


def tts_progress(text: str, turn: int) -> Event:
    return {"type": "tts.progress", "text": text, "turn": turn, "source": "loadlab"}


def tool_call(call_id: str, name: str, arguments: dict[str, Any]) -> Event:
    return {"type": "tool.call", "id": call_id, "name": name, "arguments": arguments, "at": now_ms()}


def tool_progress(call_id: str, name: str, status: str) -> Event:
    return {"type": "tool.progress", "id": call_id, "name": name, "status": status}


def tool_result(call_id: str, name: str, result: Any) -> Event:
    return {
        "type": "tool.result",
        "id": call_id,
        "name": name,
        "result": result,
        "isError": False,
        "at": now_ms(),
    }


def turn_metrics(segment_id: str, *, think_ms: float, started_at: int, stopped_at: int | None) -> Event:
    event: Event = {
        "type": "turn.metrics",
        "role": "bot",
        "segmentId": segment_id,
        "llmTtftMs": round(think_ms * 0.6, 1),
        "ttsTtfbMs": round(think_ms * 0.25, 1),
        "endToEndLatencyMs": round(think_ms, 1),
        "startedSpeakingAt": started_at,
    }
    if stopped_at is not None:
        event["stoppedSpeakingAt"] = stopped_at
    return event


def usage(turns: int, chars: int) -> Event:
    return {
        "type": "usage",
        "modelUsage": {
            "llm": {"model": "loadlab-llm", "promptTokens": 180 * turns, "completionTokens": 30 * turns},
            "tts": {"model": "loadlab-tts", "characters": chars},
            "stt": {"model": "loadlab-stt", "audioSeconds": round(4.0 * turns, 1)},
        },
    }


# --- emitter --------------------------------------------------------------------------------------------------


class Emitter:
    """Sends events allowed at the profile's level; counts them per type."""

    def __init__(self, send_text: SendText, level: EventLevel) -> None:
        self._send = send_text
        self._rank = _LEVEL_RANK[level]
        self.sent = 0

    def allows(self, level: EventLevel) -> bool:
        return self._rank >= _LEVEL_RANK[level]

    async def send(self, event: Event, level: EventLevel = EventLevel.NONE) -> None:
        if not self.allows(level):
            return
        await self._send(json.dumps(event, separators=(",", ":")))
        AUT_EVENTS.labels(event["type"]).inc()
        self.sent += 1

    async def raw(self, text: str) -> None:
        """A frame outside the vocabulary (chaos: malformed input must not end the call)."""
        await self._send(text)
        AUT_EVENTS.labels("_raw").inc()


def pick_tool(rng: random.Random) -> tuple[str, dict[str, Any], Any]:
    return rng.choice(TOOLS)
