"""A cheap energy VAD with hysteresis, for the mock AUT's turn-taking.

The mock AUT has to know when nva's persona starts and stops talking, or it deadlocks (both wait) or talks over the
persona. The persona's audio is clean recorded speech from the corpus (through LiveKit and the bridge), optionally with
nva's background noise mixed in, so energy against an adaptive noise floor is enough and costs microseconds per
window. A neural VAD would spend CPU on the mock host for no gain in what we measure.

The noise floor is a low percentile of the last few seconds of window levels: speech has gaps between words, so the
percentile sits on the background, and steady background noise (nva's optional noise bed) becomes the floor instead of
being mistaken for speech. Speech starts after `start_ms` of consecutive loud windows and ends after `end_ms` of
consecutive quiet ones (the endpointing delay a real agent would use).
"""

from __future__ import annotations

from collections import deque
from enum import StrEnum

import numpy as np

from loadlab.audio import BYTES_PER_SAMPLE, SILENCE_DBFS, rms_dbfs


class VadEvent(StrEnum):
    START = "start"
    END = "end"


class EnergyVad:
    def __init__(
        self,
        sample_rate: int,
        *,
        window_ms: int = 20,
        start_ms: int = 150,
        end_ms: int = 700,
        margin_db: float = 12.0,
        min_dbfs: float = -50.0,
        floor_history_s: float = 4.0,
        floor_percentile: float = 10.0,
        floor_every: int = 5,
    ) -> None:
        if window_ms <= 0 or start_ms < window_ms or end_ms < window_ms:
            raise ValueError("start_ms and end_ms must be at least one window")
        self.sample_rate = sample_rate
        self.window_ms = window_ms
        self.start_ms = start_ms
        self.end_ms = end_ms
        self._window_bytes = int(sample_rate * window_ms / 1000) * BYTES_PER_SAMPLE
        self._margin_db = margin_db
        self._min_dbfs = min_dbfs
        self._percentile = floor_percentile
        self._floor_every = max(1, floor_every)
        self._history: deque[float] = deque(maxlen=max(1, int(floor_history_s * 1000 / window_ms)))
        self._buf = bytearray()
        self._loud_ms = 0
        self._quiet_ms = 0
        self.speaking = False
        self.floor_dbfs = SILENCE_DBFS
        self.last_dbfs = SILENCE_DBFS
        self.windows = 0

    @property
    def threshold_dbfs(self) -> float:
        return max(self.floor_dbfs + self._margin_db, self._min_dbfs)

    def push(self, pcm: bytes) -> list[VadEvent]:
        """Feed any amount of PCM; returns the transitions it caused, in order."""
        self._buf.extend(pcm)
        events: list[VadEvent] = []
        w = self._window_bytes
        while len(self._buf) >= w:
            window = bytes(self._buf[:w])
            del self._buf[:w]
            event = self._window(rms_dbfs(window))
            if event is not None:
                events.append(event)
        return events

    def _window(self, level: float) -> VadEvent | None:
        self.windows += 1
        self.last_dbfs = level
        self._history.append(level)
        # The floor moves slowly; a percentile every few windows (100 ms by default) is plenty and is the
        # difference between the mock being cheap or not at hundreds of calls.
        if self.windows % self._floor_every == 1 or self._floor_every == 1:
            self.floor_dbfs = float(
                np.percentile(np.fromiter(self._history, dtype=np.float64), self._percentile)
            )
        if level >= self.threshold_dbfs:
            self._loud_ms += self.window_ms
            self._quiet_ms = 0
            if not self.speaking and self._loud_ms >= self.start_ms:
                self.speaking = True
                return VadEvent.START
        else:
            self._quiet_ms += self.window_ms
            self._loud_ms = 0
            if self.speaking and self._quiet_ms >= self.end_ms:
                self.speaking = False
                return VadEvent.END
        return None
