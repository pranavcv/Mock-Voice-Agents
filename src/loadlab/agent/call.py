"""One mock-agent call: a voice agent over Netra's custom websocket, built like a real one.

Three tasks per call:
- reader: the caller's audio into an energy VAD; each finished caller turn is the audio between its start and end.
- conversation: greet, then for each caller turn: mock STT -> mock LLM -> mock TTS -> paced audio back. Reprompts
  when the caller goes quiet, and hangs up (`call.ended`, `aut_ended`) when its LLM calls `end_call`.
- downlink: the paced sender (`pacer.Downlink`); a caller talking over the agent for `barge_in_ms` cuts it off.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import random
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Any

from aiohttp import WSMsgType, web

from loadlab.agent import events as ev
from loadlab.agent.pacer import Downlink, PlaybackResult
from loadlab.agent.pipeline import SYSTEM_PROMPT, Models, history_entry
from loadlab.agent.profiles import AgentProfile, EventLevel, Silence
from loadlab.audio import frame_bytes
from loadlab.vad import EnergyVad, VadEvent

log = logging.getLogger("loadlab.agent")

REPROMPT = "Are you still there?"
GREETING_REQUEST = "(The call has just connected. Greet the caller.)"
TOOL = ("lookup_booking", {"reference": "HV-1042"}, {"status": "confirmed", "nights": 2})


@dataclass
class CallRecord:
    session_id: str
    profile: str
    started_at: float = field(default_factory=time.time)
    ended_at: float | None = None
    end: str = "unknown"
    agent_turns: int = 0
    caller_turns: int = 0
    interruptions: int = 0
    reprompts: int = 0
    error: str | None = None


class AgentCall:
    def __init__(
        self, ws: web.WebSocketResponse, profile: AgentProfile, models: Models, record: CallRecord
    ) -> None:
        self._ws = ws
        self._p = profile
        self._models = models
        self._rec = record
        self._rng = random.Random()
        self._rate = profile.sample_rate
        self._lock = asyncio.Lock()
        self._vad = EnergyVad(self._rate, start_ms=profile.vad_start_ms, end_ms=profile.endpoint_ms)
        self._emit = ev.Emitter(self._send_text, profile.events)
        self._downlink = Downlink(
            self._send_bytes,
            sample_rate=self._rate,
            frame_ms=profile.frame_ms,
            lead_ms=profile.lead_ms,
            fill_silence=profile.silence == Silence.FILL,
        )
        # The caller's speech: a little audio before the VAD fires is kept, since the VAD fires late by design.
        self._preroll: deque[bytes] = deque(maxlen=max(1, (profile.vad_start_ms + 200) // 20))
        self._turn_audio = bytearray()
        self._turns: asyncio.Queue[bytes] = asyncio.Queue()
        self._history: list[dict[str, Any]] = [{"role": "system", "content": SYSTEM_PROMPT}]
        self._barge_task: asyncio.Task[None] | None = None
        self._turn_n = 0

    # --- wire ---------------------------------------------------------------------------------------------------

    async def _send_text(self, text: str) -> None:
        async with self._lock:
            await self._ws.send_str(text)

    async def _send_bytes(self, data: bytes) -> None:
        async with self._lock:
            await self._ws.send_bytes(data)

    # --- lifecycle ----------------------------------------------------------------------------------------------

    async def run(self) -> None:
        if self._p.started:
            await self._emit.send(ev.call_started(self._rec.session_id, self._rate))
        downlink = asyncio.create_task(self._downlink.run(), name="downlink")
        reader = asyncio.create_task(self._reader(), name="reader")
        talk = asyncio.create_task(self._conversation(), name="conversation")
        try:
            await asyncio.wait([reader, talk], return_when=asyncio.FIRST_COMPLETED)
            for task in (reader, talk):
                if task.done() and not task.cancelled() and task.exception() is not None:
                    exc = task.exception()
                    self._rec.error = f"{type(exc).__name__}: {exc}"
                    log.warning("call %s failed: %s", self._rec.session_id, self._rec.error)
        finally:
            for task in (talk, downlink, reader, self._barge_task):
                if task is not None:
                    task.cancel()
            await asyncio.gather(talk, downlink, reader, return_exceptions=True)
            if not self._ws.closed:
                with contextlib.suppress(Exception):
                    await asyncio.wait_for(self._ws.close(), timeout=4)
            self._rec.ended_at = time.time()

    # --- the caller's side -------------------------------------------------------------------------------------

    async def _reader(self) -> None:
        async for msg in self._ws:
            if msg.type == WSMsgType.BINARY:
                await self._on_audio(msg.data)
            elif msg.type == WSMsgType.TEXT and self._is_hangup(msg.data):
                self._rec.end = "caller_hangup"
                with contextlib.suppress(Exception):
                    await self._emit.send(ev.call_ended("user_ended", "hangup"))
                return
            elif msg.type == WSMsgType.ERROR:
                self._rec.error = "websocket error"
                break
        if self._rec.end == "unknown":
            self._rec.end = "socket_closed"

    @staticmethod
    def _is_hangup(text: str) -> bool:
        try:
            data = json.loads(text)
        except ValueError:
            return False
        return isinstance(data, dict) and data.get("type") == "hangup"

    async def _on_audio(self, data: bytes) -> None:
        if self._vad.speaking:
            self._turn_audio.extend(data)
        else:
            self._preroll.append(data)
        for event in self._vad.push(data):
            if event == VadEvent.START:
                self._turn_audio = bytearray(b"".join(self._preroll)) + bytearray(data)
                self._preroll.clear()
                if self._downlink.speaking and (self._barge_task is None or self._barge_task.done()):
                    self._barge_task = asyncio.create_task(self._barge_in())
            else:
                self._rec.caller_turns += 1
                self._turns.put_nowait(bytes(self._turn_audio))
                self._turn_audio = bytearray()

    async def _barge_in(self) -> None:
        await asyncio.sleep(max(0, self._p.barge_in_ms - self._p.vad_start_ms) / 1000.0)
        if self._vad.speaking and self._downlink.speaking:
            self._downlink.cut()
            self._rec.interruptions += 1
            await self._emit.send(ev.speech_interrupted(f"{self._rec.session_id}-b{self._turn_n}"))

    # --- the agent's side --------------------------------------------------------------------------------------

    async def _conversation(self) -> None:
        if self._p.greet:
            answer = await self._models.answer([*self._history, history_entry("user", GREETING_REQUEST)])
            await self._reply(answer.text, stt_s=0.0, llm_s=answer.seconds)
        reprompts = 0
        while True:
            try:
                audio = await asyncio.wait_for(self._turns.get(), timeout=self._p.reprompt_after_s)
            except TimeoutError:
                if (
                    reprompts < self._p.max_reprompts
                    and not self._vad.speaking
                    and not self._downlink.speaking
                ):
                    reprompts += 1
                    self._rec.reprompts += 1
                    await self._reply(REPROMPT, stt_s=0.0, llm_s=0.0)
                continue
            reprompts = 0
            heard, stt_s = await self._models.transcribe(audio, self._rate)
            if not heard:
                continue
            segment = f"{self._rec.session_id}-u{self._rec.caller_turns}"
            await self._emit.send(ev.transcript_final("user", heard, segment), EventLevel.MINIMAL)
            self._history.append(history_entry("user", heard))
            await self._emit.send(ev.agent_state("thinking"), EventLevel.REALISTIC)
            if self._rng.random() < self._p.tool_call_p:
                await self._tool_call()
            answer = await self._models.answer(self._history)
            if not self._turns.empty() or self._vad.speaking:
                continue  # the caller spoke again meanwhile: answer the latest turn instead, like a real agent
            result = await self._reply(answer.text, stt_s=stt_s, llm_s=answer.seconds)
            if answer.end_call and (result is None or result.completed):
                await self._hang_up()
                return

    async def _tool_call(self) -> None:
        name, args, result = TOOL
        call_id = f"call_{self._rng.getrandbits(48):012x}"
        await self._emit.send(ev.tool_call(call_id, name, args), EventLevel.REALISTIC)
        await asyncio.sleep(self._rng.uniform(0.2, 0.8))
        await self._emit.send(ev.tool_result(call_id, name, result), EventLevel.REALISTIC)

    async def _reply(self, text: str, *, stt_s: float, llm_s: float) -> PlaybackResult | None:
        if not text.strip():
            return None
        pcm, tts_s = await self._models.speak(text, self._rate)
        if not pcm:
            return None
        self._turn_n += 1
        self._rec.agent_turns += 1
        turn = self._turn_n
        segment = f"{self._rec.session_id}-b{turn}"
        await self._emit.send(ev.agent_state("speaking"), EventLevel.REALISTIC)
        await self._emit.send(ev.speech(True, "bot", turn), EventLevel.REALISTIC)
        started_ms = ev.now_ms()
        playback = self._downlink.say(pcm)
        seconds = len(pcm) / frame_bytes(self._rate, 1000)
        partial = asyncio.create_task(self._partial(text, segment, seconds))
        try:
            result = await playback
        finally:
            partial.cancel()
            await asyncio.gather(partial, return_exceptions=True)
        if result.completed:
            spoken = text
            await self._emit.send(ev.transcript_final("bot", spoken, segment), EventLevel.MINIMAL)
        else:
            words = text.split()
            spoken = " ".join(
                words[: max(1, round(len(words) * result.played_s / max(result.total_s, 1e-6)))]
            )
            await self._emit.send(
                ev.transcript_final("bot", spoken, segment, interrupted=True), EventLevel.MINIMAL
            )
        self._history.append(history_entry("assistant", spoken))
        await self._emit.send(ev.speech(False, "bot", turn), EventLevel.REALISTIC)
        await self._emit.send(
            ev.turn_metrics(
                segment,
                stt_ms=stt_s * 1000,
                llm_ms=llm_s * 1000,
                tts_ms=tts_s * 1000,
                started_at=started_ms,
                stopped_at=ev.now_ms(),
            ),
            EventLevel.REALISTIC,
        )
        await self._emit.send(ev.agent_state("listening"), EventLevel.REALISTIC)
        return result

    async def _partial(self, text: str, segment: str, seconds: float) -> None:
        """One interim bot transcript halfway through, as agents that stream transcripts send."""
        words = text.split()
        if not words or not self._emit.allows(EventLevel.REALISTIC):
            return
        await asyncio.sleep(seconds / 2)
        await self._emit.send(ev.transcript_partial("bot", " ".join(words[: len(words) // 2 or 1]), segment))

    async def _hang_up(self) -> None:
        self._rec.end = "agent_hangup"
        await self._emit.send(ev.call_ended("aut_ended", "loadlab: conversation finished"))
        await self._ws.close()
