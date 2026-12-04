"""The mock agent's audio send side: one utterance at a time, paced like a streaming TTS.

A real agent streams audio about as fast as it plays, slightly ahead, never far ahead, so a barge-in only has a
little audio to clear on the caller's side. Frame `i` of an utterance is sent at `t0 + i * frame - lead`. The schedule
is absolute (each due time comes from `t0`, not from the previous send), so timer jitter does not accumulate.
"""

from __future__ import annotations

import asyncio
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
        clock: Clock = time.monotonic,
        sleep: Sleep = asyncio.sleep,
    ) -> None:
        self._send = send
        self._bytes_per_s = sample_rate * BYTES_PER_SAMPLE
        self._frame_ms = frame_ms
        self._lead_s = lead_ms / 1000.0
        self._fill = fill_silence
        self._clock = clock
        self._sleep = sleep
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
        n = int(self._bytes_per_s * self._frame_ms / 1000.0)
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

                delay = next_due - self._lead_s - self._clock()
                if delay > 0:
                    await self._sleep(delay)
                await self._send(chunk)
                self.bytes_sent += len(chunk)
                next_due += len(chunk) / self._bytes_per_s
                self._horizon = next_due
        finally:
            if self._current is not None:
                now = self._clock()
                self._finish(self._current, completed=False, now=now, next_due=now)
