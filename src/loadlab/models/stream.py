"""Pieces the streaming vendors share: where speech starts and ends in an STT stream, and paced TTS audio."""

from __future__ import annotations

import asyncio
import random
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from enum import StrEnum

import numpy as np

from loadlab.models.profiles import ModelProfile

#: RMS of 16-bit samples above which a frame is speech. TTS speech sits in the thousands, line silence near 0.
SPEECH_RMS = 400.0
#: How often an interim goes out while speech continues.
INTERIM_EVERY_S = 0.5


class Mark(StrEnum):
    START = "start"
    INTERIM = "interim"
    END = "end"


@dataclass(frozen=True, slots=True)
class Cue:
    mark: Mark
    #: Seconds from the first loud frame to the last one: the length of what was said, pauses included.
    span_s: float
    start_s: float  # stream time of the first loud frame


class Segmenter:
    """Energy endpointing for one streamed STT session. Audio in, start / interim / end cues out."""

    def __init__(self, sample_rate: int, endpoint_ms: int) -> None:
        self.rate = sample_rate
        self.endpoint_s = endpoint_ms / 1000.0
        self.elapsed_s = 0.0
        self._start: float | None = None
        self._last_loud = 0.0
        self._since_interim = 0.0
        self._carry = b""

    @property
    def speaking(self) -> bool:
        return self._start is not None

    @property
    def span_s(self) -> float:
        return 0.0 if self._start is None else self._last_loud - self._start

    def feed(self, pcm: bytes) -> list[Cue]:
        data = self._carry + pcm
        usable = len(data) - len(data) % 2
        self._carry = data[usable:]
        if not usable:
            return []
        samples = np.frombuffer(data[:usable], dtype="<i2").astype(np.float64)
        seconds = samples.size / self.rate
        loud = float(np.sqrt(np.mean(samples * samples))) >= SPEECH_RMS
        cues: list[Cue] = []
        if loud:
            if self._start is None:
                self._start = self.elapsed_s
                self._since_interim = 0.0
                cues.append(Cue(Mark.START, 0.0, self._start))
            self._last_loud = self.elapsed_s + seconds
            self._since_interim += seconds
            if self._since_interim >= INTERIM_EVERY_S:
                self._since_interim = 0.0
                cues.append(Cue(Mark.INTERIM, self.span_s, self._start))
        elif self._start is not None and self.elapsed_s + seconds - self._last_loud >= self.endpoint_s:
            cues.append(self.flush())
        self.elapsed_s += seconds
        return cues

    def flush(self) -> Cue:
        """End the current segment now (a client's finalize)."""
        cue = Cue(Mark.END, self.span_s, self._start if self._start is not None else self.elapsed_s)
        self._start = None
        return cue


def timed_words(text: str, start_s: float, span_s: float) -> list[tuple[str, float, float]]:
    """`(word, start, end)` spread evenly over the segment: enough for a client that reads word timings."""
    ws = text.split()
    if not ws:
        return []
    step = max(span_s, 0.1 * len(ws)) / len(ws)
    return [(w, round(start_s + i * step, 3), round(start_s + (i + 1) * step, 3)) for i, w in enumerate(ws)]


async def paced(
    pcm: bytes,
    rate: int,
    profile: ModelProfile,
    rng: random.Random,
    send: Callable[[bytes], Awaitable[None]],
    *,
    cancelled: Callable[[], bool] = lambda: False,
) -> None:
    """Send `pcm` the way a streaming TTS does: after a first-byte delay, in chunks faster than real time."""
    await asyncio.sleep(profile.tts_ttfb.sample_s(rng))
    chunk = max(2, int(rate * profile.tts_chunk_ms / 1000.0) * 2)
    interval = profile.tts_chunk_ms / 1000.0 / profile.tts_speed_x
    try:
        for i in range(0, len(pcm), chunk):
            if cancelled():
                return
            await send(pcm[i : i + chunk])
            await asyncio.sleep(interval)
    except ConnectionResetError:
        return  # the client left mid-sentence (barge-in, hang-up): normal
