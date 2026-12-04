"""The JSON events the mock agent sends, in Netra's custom websocket vocabulary.

nva acts on `call.started` (the call's id and audio rate), `speech.started` / `speech.stopped`,
`transcript.final`, `tool.call` / `tool.result` and `call.ended`; it ignores the rest, as it ignores anything it does
not know. How many are sent is the profile's `EventLevel`.
"""

from __future__ import annotations

import json
import time
from collections.abc import Awaitable, Callable
from typing import Any

from loadlab.agent.profiles import EventLevel

Event = dict[str, Any]
SendText = Callable[[str], Awaitable[None]]

_LEVEL_RANK = {EventLevel.NONE: 0, EventLevel.MINIMAL: 1, EventLevel.REALISTIC: 2}


def now_ms() -> int:
    return int(time.time() * 1000)


def call_started(session_id: str, sample_rate: int) -> Event:
    return {
        "type": "call.started",
        "callId": session_id,
        "platformSessionId": session_id,
        "sampleRate": sample_rate,
        "at": now_ms(),
    }


def call_ended(reason: str, raw_reason: str) -> Event:
    return {"type": "call.ended", "reason": reason, "rawReason": raw_reason, "at": now_ms()}


def agent_state(state: str) -> Event:
    return {"type": "agent.state", "state": state, "at": now_ms()}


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


def tool_call(call_id: str, name: str, arguments: dict[str, Any]) -> Event:
    return {"type": "tool.call", "id": call_id, "name": name, "arguments": arguments, "at": now_ms()}


def tool_result(call_id: str, name: str, result: Any) -> Event:
    return {
        "type": "tool.result",
        "id": call_id,
        "name": name,
        "result": result,
        "isError": False,
        "at": now_ms(),
    }


def turn_metrics(
    segment_id: str, *, stt_ms: float, llm_ms: float, tts_ms: float, started_at: int, stopped_at: int
) -> Event:
    return {
        "type": "turn.metrics",
        "role": "bot",
        "segmentId": segment_id,
        "sttMs": round(stt_ms, 1),
        "llmTtftMs": round(llm_ms, 1),
        "ttsTtfbMs": round(tts_ms, 1),
        "endToEndLatencyMs": round(stt_ms + llm_ms + tts_ms, 1),
        "startedSpeakingAt": started_at,
        "stoppedSpeakingAt": stopped_at,
    }


class Emitter:
    """Sends the events allowed at the profile's level."""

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
        self.sent += 1
