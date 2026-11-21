"""One mock-AUT call: turn-taking over a websocket, plus the outside measurements of our system.

Three tasks per call:
- reader: uplink audio from the bridge (nva's persona) into the VAD and the probes; JSON from the bridge (`hangup`).
- conversation: greet, wait for the persona's turn to end, "think", answer with a random recorded utterance; reprompt
  on silence; hang up after the profile's turn count.
- downlink: the paced sender (`pacer.Downlink`).

The call ends when the bridge hangs up or closes, when the AUT hangs up, or when chaos drops the socket. The record
written at the end is one JSONL line, joined to nva's end-of-call report by `platformSessionId`.
"""

from __future__ import annotations

import asyncio
import contextlib
import random
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from typing import Any

from aiohttp import WSMsgType, web

from loadlab.audio import duration_s
from loadlab.aut import events as ev
from loadlab.aut.capture import UplinkCapture
from loadlab.aut.pacer import Downlink, PlaybackResult
from loadlab.aut.profiles import AutProfile, EventLevel, Silence
from loadlab.corpus import Bucket, Clip, Corpus, Role, pcm_key
from loadlab.metrics import (
    AUT_BOT_TURNS,
    AUT_DOWNLINK_BYTES,
    AUT_INTERRUPTIONS,
    AUT_PACER_LATENESS,
    AUT_PERSONA_LATENCY,
    AUT_REPROMPTS,
    AUT_UPLINK_BYTES,
    AUT_UPLINK_GAP,
    AUT_UPLINK_GAPS_OVER_100MS,
)
from loadlab.vad import EnergyVad, VadEvent

USAGE_EVERY_TURNS = 5
GAP_THRESHOLD_S = 0.1
GREETING_BUCKETS = {"short": 0.4, "medium": 0.6}
REPROMPT_BUCKETS = {"short": 1.0}

Monotonic = Callable[[], float]


@dataclass
class CallRecord:
    session_id: str
    profile: str
    seed: int
    remote: str | None
    started_at: float = field(default_factory=time.time)
    ended_at: float | None = None
    end: str = "unknown"
    sample_rate: int = 16000
    bot_turns: int = 0
    bot_completed: int = 0
    user_turns: int = 0
    interruptions: int = 0
    reprompts: int = 0
    tool_calls: int = 0
    persona_latency_ms: list[float] = field(default_factory=list)
    uplink_frames: int = 0
    uplink_bytes: int = 0
    uplink_max_gap_ms: float = 0.0
    uplink_gaps_over_100ms: int = 0
    uplink_speech_s: float = 0.0
    downlink_bytes: int = 0
    events_sent: int = 0
    pacer_max_late_ms: float = 0.0
    chaos: list[str] = field(default_factory=list)
    error: str | None = None

    def to_json(self) -> dict[str, Any]:
        return asdict(self)


class AutCall:
    def __init__(
        self,
        ws: web.WebSocketResponse,
        profile: AutProfile,
        corpus: Corpus,
        record: CallRecord,
        *,
        abort: Callable[[], None] | None = None,
        clock: Monotonic = time.monotonic,
        capture: UplinkCapture | None = None,
    ) -> None:
        self._ws = ws
        self._p = profile
        self._corpus = corpus
        self._rec = record
        self._rng = random.Random(record.seed)
        self._abort = abort
        self._clock = clock
        self._capture = capture
        self._lock = asyncio.Lock()
        self._rate = profile.sample_rate
        self._pcm = pcm_key(profile.sample_rate)
        self._vad = EnergyVad(profile.sample_rate, start_ms=profile.vad_start_ms, end_ms=profile.endpoint_ms)
        self._emit = ev.Emitter(self._send_text, profile.events)
        self._downlink = Downlink(
            self._send_bytes,
            sample_rate=profile.sample_rate,
            frame_ms=profile.frame_ms,
            lead_ms=profile.lead_ms,
            fill_silence=profile.silence == Silence.FILL,
            odd_frames=profile.chaos.odd_frames,
            burst=profile.chaos.burst,
            rng=random.Random(record.seed + 1),
            clock=clock,
            on_lateness=self._lateness,
        )
        self._user_turn = asyncio.Event()  # the persona finished a turn we have not answered yet
        self._awaiting_reply_since: float | None = None
        self._last_frame_at: float | None = None
        self._barge_task: asyncio.Task[None] | None = None
        hi = profile.turns[1]
        self._turn_target = self._rng.randint(*profile.turns) if hi > 0 else 0
        self._bot_n = 0

    # --- wire ---------------------------------------------------------------------------------------------------

    async def _send_text(self, text: str) -> None:
        async with self._lock:
            await self._ws.send_str(text)
        self._rec.events_sent += 1

    async def _send_bytes(self, data: bytes) -> None:
        async with self._lock:
            await self._ws.send_bytes(data)
        self._rec.downlink_bytes += len(data)
        AUT_DOWNLINK_BYTES.inc(len(data))

    def _lateness(self, late_s: float) -> None:
        AUT_PACER_LATENESS.observe(late_s)
        self._rec.pacer_max_late_ms = max(self._rec.pacer_max_late_ms, late_s * 1000.0)

    # --- lifecycle ----------------------------------------------------------------------------------------------

    async def run(self) -> None:
        await self._emit.send(ev.call_started(self._rec.session_id, self._rate))
        downlink = asyncio.create_task(self._downlink.run(), name="downlink")
        reader = asyncio.create_task(self._reader(), name="reader")
        talk = asyncio.create_task(self._conversation(), name="conversation")
        extras = [asyncio.create_task(t) for t in self._chaos_tasks()]
        try:
            await asyncio.wait([reader, talk, *extras], return_when=asyncio.FIRST_COMPLETED)
            for task in (reader, talk, *extras):
                if task.done() and not task.cancelled() and task.exception() is not None:
                    exc = task.exception()
                    self._rec.error = type(exc).__name__
        finally:
            for task in (talk, downlink, reader, *extras, self._barge_task):
                if task is not None:
                    task.cancel()
            await asyncio.gather(talk, downlink, reader, *extras, return_exceptions=True)
            if not self._ws.closed:
                with contextlib.suppress(Exception):
                    await asyncio.wait_for(self._ws.close(), timeout=4)
            self._rec.ended_at = time.time()
            if self._capture is not None:
                self._capture.close()

    def _chaos_tasks(self) -> list[Any]:
        chaos = self._p.chaos
        tasks: list[Any] = []
        if chaos.drop and self._rng.random() < chaos.drop:
            tasks.append(self._chaos_drop(self._rng.uniform(*chaos.drop_after_s)))
        if chaos.malformed and self._rng.random() < chaos.malformed:
            tasks.append(self._chaos_malformed(self._rng.uniform(3.0, 20.0)))
        return tasks

    async def _chaos_drop(self, after_s: float) -> None:
        await asyncio.sleep(after_s)
        self._rec.chaos.append("drop")
        self._rec.end = "chaos_drop"
        if self._abort is not None:
            self._abort()

    async def _chaos_malformed(self, after_s: float) -> None:
        await asyncio.sleep(after_s)
        self._rec.chaos.append("malformed")
        await self._emit.raw("this is not json {")
        await self._emit.raw('{"type":"loadlab.unknown_event","value":1}')
        await asyncio.Event().wait()  # stay pending: finishing must not end the call

    # --- uplink -------------------------------------------------------------------------------------------------

    async def _reader(self) -> None:
        async for msg in self._ws:
            if msg.type == WSMsgType.BINARY:
                await self._on_audio(msg.data)
            elif msg.type == WSMsgType.TEXT:
                if await self._on_text(msg.data):
                    return
            elif msg.type == WSMsgType.ERROR:
                self._rec.error = "websocket error"
                break
        if self._rec.end == "unknown":
            self._rec.end = "socket_closed"

    async def _on_text(self, text: str) -> bool:
        """True when the bridge hung up."""
        import json

        try:
            data = json.loads(text)
        except ValueError:
            return False
        if isinstance(data, dict) and data.get("type") == "hangup":
            if self._rec.end == "unknown":
                self._rec.end = "bridge_hangup"
            # The bridge closes right after sending hangup and never reads this; a real agent sends it anyway.
            with contextlib.suppress(Exception):
                await self._emit.send(ev.call_ended("user_ended", "hangup"))
            return True
        return False

    async def _on_audio(self, data: bytes) -> None:
        now = self._clock()
        rec = self._rec
        if self._last_frame_at is not None:
            gap = now - self._last_frame_at
            AUT_UPLINK_GAP.observe(gap)
            if gap > GAP_THRESHOLD_S:
                rec.uplink_gaps_over_100ms += 1
                AUT_UPLINK_GAPS_OVER_100MS.inc()
            rec.uplink_max_gap_ms = max(rec.uplink_max_gap_ms, gap * 1000.0)
        self._last_frame_at = now
        if self._capture is not None:
            self._capture.write(now, data)
        rec.uplink_frames += 1
        rec.uplink_bytes += len(data)
        AUT_UPLINK_BYTES.inc(len(data))
        if self._vad.speaking:
            rec.uplink_speech_s += duration_s(len(data), self._rate)
        for event in self._vad.push(data):
            if event == VadEvent.START:
                await self._on_user_start(now)
            else:
                await self._on_user_end()

    async def _on_user_start(self, now: float) -> None:
        onset = now - self._p.vad_start_ms / 1000.0
        if self._awaiting_reply_since is not None:
            latency = onset - self._awaiting_reply_since
            if latency >= 0:
                self._rec.persona_latency_ms.append(round(latency * 1000.0, 1))
                AUT_PERSONA_LATENCY.labels(self._p.name).observe(latency)
            self._awaiting_reply_since = None
        await self._emit.send(ev.user_state("speaking"), EventLevel.FIREHOSE)
        if self._downlink.speaking and (self._barge_task is None or self._barge_task.done()):
            self._barge_task = asyncio.create_task(self._barge_in())

    async def _on_user_end(self) -> None:
        self._rec.user_turns += 1
        self._user_turn.set()
        await self._emit.send(ev.user_state("listening"), EventLevel.FIREHOSE)

    async def _barge_in(self) -> None:
        await asyncio.sleep(max(0, self._p.barge_in_ms - self._p.vad_start_ms) / 1000.0)
        if self._vad.speaking and self._downlink.speaking:
            self._downlink.cut()
            self._rec.interruptions += 1
            AUT_INTERRUPTIONS.inc()
            await self._emit.send(ev.speech_interrupted(f"{self._rec.session_id}-b{self._bot_n}"))

    # --- conversation -------------------------------------------------------------------------------------------

    async def _conversation(self) -> None:
        if self._p.greet:
            await self._speak(self._corpus.pick(Role.AUT, self._rng, GREETING_BUCKETS), think_ms=0.0)
        reprompts_in_row = 0
        while True:
            try:
                await asyncio.wait_for(self._user_turn.wait(), timeout=self._p.reprompt_after_s)
            except TimeoutError:
                if reprompts_in_row < self._p.max_reprompts and not self._vad.speaking:
                    reprompts_in_row += 1
                    self._rec.reprompts += 1
                    AUT_REPROMPTS.inc()
                    await self._speak(self._corpus.pick(Role.AUT, self._rng, REPROMPT_BUCKETS), think_ms=0.0)
                continue
            self._user_turn.clear()
            reprompts_in_row = 0

            clip = self._corpus.pick(Role.AUT, self._rng, self._p.buckets)
            turn_id = f"{self._rec.session_id}-b{self._bot_n + 1}"
            heard = self._corpus.pick(Role.PERSONA, self._rng)  # what "our STT" heard: plausible text
            await self._emit.send(
                ev.transcript_final("user", heard.text, f"{self._rec.session_id}-u{self._rec.user_turns}"),
                EventLevel.MINIMAL,
            )
            await self._emit.send(ev.agent_state("thinking"), EventLevel.REALISTIC)
            think_s = self._p.think.sample_s(self._rng)
            await self._think(think_s, clip.text, turn_id)
            if self._rng.random() < self._p.tool_call_p:
                await self._tool_call()
            if self._vad.speaking:
                continue  # the persona started talking again: wait for it to finish, like a real agent
            result = await self._speak(clip, think_ms=think_s * 1000.0)
            if self._turn_target and self._bot_n >= self._turn_target and result.completed:
                await self._hang_up()
                return

    async def _think(self, think_s: float, text: str, turn_id: str) -> None:
        if not self._emit.allows(EventLevel.FIREHOSE):
            await asyncio.sleep(think_s)
            return
        tokens = [w + " " for w in text.split()] or [text]
        step = think_s / (len(tokens) + 1)
        for token in tokens:
            await asyncio.sleep(step)
            await self._emit.send(ev.llm_output(token, turn_id), EventLevel.FIREHOSE)
        await asyncio.sleep(step)

    async def _tool_call(self) -> None:
        name, args, result = ev.pick_tool(self._rng)
        call_id = f"call_{self._rng.getrandbits(48):012x}"
        self._rec.tool_calls += 1
        await self._emit.send(ev.tool_call(call_id, name, args), EventLevel.REALISTIC)
        await self._emit.send(ev.tool_progress(call_id, name, "started"), EventLevel.REALISTIC)
        await asyncio.sleep(self._p.tool_latency.sample_s(self._rng))
        await self._emit.send(ev.tool_progress(call_id, name, "done"), EventLevel.REALISTIC)
        await self._emit.send(ev.tool_result(call_id, name, result), EventLevel.REALISTIC)

    async def _speak(self, clip: Clip, *, think_ms: float) -> PlaybackResult:
        self._bot_n += 1
        self._rec.bot_turns += 1
        AUT_BOT_TURNS.inc()
        turn = self._bot_n
        segment = f"{self._rec.session_id}-b{turn}"
        await self._emit.send(ev.agent_state("speaking"), EventLevel.REALISTIC)
        await self._emit.send(ev.speech(True, "bot", turn), EventLevel.REALISTIC)
        await self._emit.send(ev.tts_input(clip.text), EventLevel.FIREHOSE)
        started_ms = ev.now_ms()
        playback = self._downlink.say(self._corpus.audio(clip, self._pcm))
        partials = asyncio.create_task(self._partials(clip, segment, turn))
        try:
            result = await playback
        finally:
            partials.cancel()
            await asyncio.gather(partials, return_exceptions=True)

        if result.completed:
            self._rec.bot_completed += 1
            self._awaiting_reply_since = result.ended_at
            await self._emit.send(ev.transcript_final("bot", clip.text, segment), EventLevel.MINIMAL)
        else:
            words = clip.text.split()
            spoken = " ".join(
                words[: max(1, round(len(words) * result.played_s / max(result.total_s, 1e-6)))]
            )
            await self._emit.send(
                ev.transcript_final("bot", spoken, segment, interrupted=True), EventLevel.MINIMAL
            )
        await self._emit.send(ev.speech(False, "bot", turn), EventLevel.REALISTIC)
        await self._emit.send(
            ev.turn_metrics(segment, think_ms=think_ms, started_at=started_ms, stopped_at=ev.now_ms()),
            EventLevel.REALISTIC,
        )
        await self._emit.send(ev.agent_state("listening"), EventLevel.REALISTIC)
        if turn % USAGE_EVERY_TURNS == 0:
            await self._emit.send(ev.usage(turn, len(clip.text) * turn), EventLevel.REALISTIC)
        return result

    async def _partials(self, clip: Clip, segment: str, turn: int) -> None:
        """Interim bot transcripts while speaking: one at the midpoint, or every 200 ms on the firehose."""
        words = clip.text.split()
        if not words or not self._emit.allows(EventLevel.REALISTIC):
            return
        if not self._emit.allows(EventLevel.FIREHOSE):
            await asyncio.sleep(clip.duration_s / 2)
            await self._emit.send(
                ev.transcript_partial("bot", " ".join(words[: len(words) // 2 or 1]), segment)
            )
            return
        step = 0.2
        elapsed = 0.0
        while elapsed < clip.duration_s:
            await asyncio.sleep(step)
            elapsed += step
            n = max(1, round(len(words) * min(1.0, elapsed / max(clip.duration_s, 1e-6))))
            await self._emit.send(ev.transcript_partial("bot", " ".join(words[:n]), segment))
            await self._emit.send(ev.tts_progress(" ".join(words[:n]), turn))

    async def _hang_up(self) -> None:
        self._rec.end = "aut_hangup"
        await self._emit.send(ev.call_ended("aut_ended", "loadlab: conversation finished"))
        await self._ws.close()


def is_bucket_weights(weights: dict[str, float]) -> bool:
    return all(k in {b.value for b in Bucket} for k in weights)
