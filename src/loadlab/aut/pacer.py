"""The mock AUT's audio send side: one utterance at a time, paced like a streaming TTS.

Why pace at all: the bridge reads the AUT's socket in one ordered loop and plays audio through a 200 ms queue
(`netra-bridge/src/bridge/relay.py`, `room/bridge_room.py`). An agent that bursts a whole utterance makes the bridge
hold every later event until the audio before it has nearly played, and a barge-in can only clear the last 200 ms.
Real agents stream audio about as fast as it plays, so frame `i` of an utterance is sent at `t0 + i * frame - lead`:
always slightly ahead, never far ahead.

The schedule is absolute (each due time is computed from `t0`, not from the previous send), so timer jitter does not
accumulate into drift. A frame sent after its own playout time is reported as pacer lateness: a health metric of the mock itself
(non-zero means the mock fell behind and the bridge's queue ran dry).
"""

from __future__ import annotations

import asyncio
import random
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from loadlab.audio import BYTES_PER_SAMPLE

Clock = Callable[[], float]
Sleep = Callable[[float], Awaitable[None]]


@dataclass(frozen=True, slots=True)
class PlaybackResult:
    completed: bool
    played_s: float  # how much of the utterance had reached its playout time (cut ones: up to the cut)
    total_s: float
    ended_at: float  # clock time the utterance stops being heard: its scheduled end, or the cut


@dataclass(slots=True)
class _Playback:
    pcm: bytes
    future: asyncio.Future[PlaybackResult]
    pos: int = 0
    start_due: float | None = None
    cut: bool = False


class Downlink:
    def __init__(
        self,
        send: Callable[[bytes], Awaitable[None]],
        *,
        sample_rate: int,
        frame_ms: int = 20,
        lead_ms: int = 100,
        fill_silence: bool = False,
        odd_frames: bool = False,
        burst: bool = False,
        rng: random.Random | None = None,
        clock: Clock = time.monotonic,
        sleep: Sleep = asyncio.sleep,
        on_lateness: Callable[[float], None] | None = None,
    ) -> None:
        self._send = send
        self._bytes_per_s = sample_rate * BYTES_PER_SAMPLE
        self._frame_ms = frame_ms
        self._lead_s = lead_ms / 1000.0
        self._fill = fill_silence
        self._odd = odd_frames
        self._burst = burst
        self._rng = rng or random.Random()
        self._clock = clock
        self._sleep = sleep
        self._on_lateness = on_lateness
        self._current: _Playback | None = None
        self._wake = asyncio.Event()
        self._horizon = 0.0  # when the last scheduled audio finishes playing
        self.bytes_sent = 0

    @property
    def speaking(self) -> bool:
        return self._current is not None

    def say(self, pcm: bytes) -> asyncio.Future[PlaybackResult]:
        if self._current is not None:
            raise RuntimeError("already speaking")
        future: asyncio.Future[PlaybackResult] = asyncio.get_running_loop().create_future()
        self._current = _Playback(pcm=pcm, future=future)
        self._wake.set()
        return future

    def cut(self) -> None:
        """Stop the current utterance at the next frame boundary."""
        if self._current is not None:
            self._current.cut = True
            self._wake.set()

    def _frame_len(self) -> int:
        ms = self._rng.uniform(7, 33) if self._odd else self._frame_ms
        n = int(self._bytes_per_s * ms / 1000.0)
        return max(BYTES_PER_SAMPLE, n - n % BYTES_PER_SAMPLE)

    def _finish(self, playback: _Playback, *, completed: bool, now: float, next_due: float) -> None:
        total_s = len(playback.pcm) / self._bytes_per_s
        start = playback.start_due if playback.start_due is not None else now
        if completed:
            result = PlaybackResult(True, total_s, total_s, next_due)
        else:
            played = min(max(0.0, now - start), playback.pos / self._bytes_per_s)
            result = PlaybackResult(False, played, total_s, now)
        if not playback.future.done():
            playback.future.set_result(result)
        self._current = None

    async def run(self) -> None:
        next_due: float | None = None
        try:
            while True:
                if self._current is None and not self._fill:
                    self._wake.clear()
                    await self._wake.wait()
                    next_due = None
                now = self._clock()
                if next_due is None:
                    next_due = max(now, self._horizon)

                playback = self._current
                if playback is not None and playback.cut:
                    self._finish(playback, completed=False, now=now, next_due=next_due)
                    self._horizon = now
                    continue
                if playback is not None:
                    if playback.start_due is None:
                        playback.start_due = next_due
                    chunk = playback.pcm[playback.pos : playback.pos + self._frame_len()]
                    if not chunk:
                        self._finish(playback, completed=True, now=now, next_due=next_due)
                        self._horizon = next_due
                        continue
                    playback.pos += len(chunk)
                else:
                    chunk = bytes(self._frame_len())

                if not self._burst:
                    send_at = next_due - self._lead_s
                    delay = send_at - self._clock()
                    if delay > 0:
                        await self._sleep(delay)
                    if self._on_lateness is not None:
                        # Late means sent after the frame should already be playing: the bridge's queue ran dry.
                        # Sending early (the lead) is the plan, so it is never counted.
                        self._on_lateness(max(0.0, self._clock() - next_due))
                await self._send(chunk)
                self.bytes_sent += len(chunk)
                next_due += len(chunk) / self._bytes_per_s
                self._horizon = next_due
        finally:
            if self._current is not None:
                now = self._clock()
                self._finish(self._current, completed=False, now=now, next_due=now)
