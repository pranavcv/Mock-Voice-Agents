"""The mock agent's ears, brain and voice: the mock models service, called over HTTP like a real vendor.

The agent is "loadlab-agent" to the models service, which answers it with agent lines in the agent's voice, so
the two sides of a call sound like two people. Every call costs the models service what a real agent would.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Any

import aiohttp
import numpy as np
import soxr

from loadlab.audio import wav_bytes

AGENT_MODEL = "loadlab-agent"
TTS_RATE = 24000  # what `audio/speech` sends as `pcm`
SYSTEM_PROMPT = (
    "You are the front desk of a hotel answering a phone call. Be brief and helpful. "
    "Call end_call once the caller's request is handled and they have said goodbye."
)
END_CALL_TOOL = {
    "type": "function",
    "function": {
        "name": "end_call",
        "description": "Hang up once the conversation is over.",
        "parameters": {
            "type": "object",
            "properties": {"outcome": {"type": "string"}, "goal_achieved": {"type": "boolean"}},
            "required": ["outcome", "goal_achieved"],
        },
    },
}


@dataclass(frozen=True, slots=True)
class Answer:
    text: str
    end_call: bool
    seconds: float  # time to the full answer


class Models:
    """One shared HTTP client for every call in the process."""

    def __init__(self, base_url: str, api_key: str = "loadlab") -> None:
        self.base_url = base_url.rstrip("/")
        self._headers = {"Authorization": f"Bearer {api_key}"}
        self._session: aiohttp.ClientSession | None = None

    async def _http(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(
                headers=self._headers, timeout=aiohttp.ClientTimeout(total=60, sock_read=15)
            )
        return self._session

    async def close(self) -> None:
        if self._session is not None:
            await self._session.close()

    async def transcribe(self, pcm: bytes, rate: int) -> tuple[str, float]:
        started = time.monotonic()
        form = aiohttp.FormData()
        form.add_field("file", wav_bytes(pcm, rate), filename="speech.wav", content_type="audio/wav")
        form.add_field("model", AGENT_MODEL)
        form.add_field("response_format", "json")
        http = await self._http()
        async with http.post(f"{self.base_url}/audio/transcriptions", data=form) as resp:
            resp.raise_for_status()
            text = str((await resp.json()).get("text") or "")
        return text, time.monotonic() - started

    async def answer(self, messages: list[dict[str, Any]]) -> Answer:
        started = time.monotonic()
        body = {"model": AGENT_MODEL, "messages": messages, "tools": [END_CALL_TOOL], "stream": False}
        http = await self._http()
        async with http.post(f"{self.base_url}/chat/completions", json=body) as resp:
            resp.raise_for_status()
            data = await resp.json()
        message = data["choices"][0]["message"]
        calls = message.get("tool_calls") or []
        ended = any(c.get("function", {}).get("name") == "end_call" for c in calls)
        return Answer(str(message.get("content") or ""), ended, time.monotonic() - started)

    async def speak(self, text: str, rate: int) -> tuple[bytes, float]:
        """PCM at `rate`, and the time to its first byte.

        ponytail: the whole answer is fetched before it plays, which adds the download time (about a quarter of
        the audio's length) to every turn; streaming it into the pacer would remove that.
        """
        started = time.monotonic()
        first: float | None = None
        body = {"model": AGENT_MODEL, "input": text, "voice": "agent", "response_format": "pcm"}
        http = await self._http()
        chunks: list[bytes] = []
        async with http.post(f"{self.base_url}/audio/speech", json=body) as resp:
            resp.raise_for_status()
            async for chunk in resp.content.iter_any():
                if first is None:
                    first = time.monotonic() - started
                chunks.append(chunk)
        pcm = b"".join(chunks)
        if rate != TTS_RATE and pcm:
            out = soxr.resample(np.frombuffer(pcm[: len(pcm) - len(pcm) % 2], dtype="<i2"), TTS_RATE, rate)
            pcm = np.asarray(out, dtype="<i2").tobytes()
        return pcm, first if first is not None else time.monotonic() - started


def history_entry(role: str, text: str) -> dict[str, Any]:
    return {"role": role, "content": text}
