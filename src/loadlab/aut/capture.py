"""Save the persona audio the mock AUT receives, with each frame's arrival time, for stutter analysis afterwards.

Per call, in the capture directory:
- `<session>.pcm`: the frames exactly as received (s16le mono at the call's rate), back to back;
- `<session>.arrivals`: one record per frame, `<d` seconds since the call started and `<I` bytes;
- `<session>.json`: rate and totals, written when the call ends.

Cheap on purpose (the mock must stay far cheaper than what it loads): no decoding, no timeline building, buffered
appends only. `loadlab audio analyze` rebuilds what a listener heard and finds the dropouts.
"""

from __future__ import annotations

import json
import struct
from pathlib import Path
from typing import IO

ARRIVAL = struct.Struct("<dI")


class UplinkCapture:
    def __init__(self, directory: Path, session_id: str, sample_rate: int, t0: float) -> None:
        directory.mkdir(parents=True, exist_ok=True)
        self._dir = directory
        self._session_id = session_id
        self._rate = sample_rate
        self._t0 = t0
        self._pcm: IO[bytes] = (directory / f"{session_id}.pcm").open("wb", buffering=256 * 1024)
        self._arrivals: IO[bytes] = (directory / f"{session_id}.arrivals").open("wb", buffering=64 * 1024)
        self.frames = 0
        self.bytes = 0
        self._closed = False

    def write(self, now: float, data: bytes) -> None:
        if self._closed:
            return
        self._arrivals.write(ARRIVAL.pack(now - self._t0, len(data)))
        self._pcm.write(data)
        self.frames += 1
        self.bytes += len(data)

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._pcm.close()
        self._arrivals.close()
        meta = {
            "session_id": self._session_id,
            "sample_rate": self._rate,
            "frames": self.frames,
            "bytes": self.bytes,
        }
        (self._dir / f"{self._session_id}.json").write_text(json.dumps(meta))
