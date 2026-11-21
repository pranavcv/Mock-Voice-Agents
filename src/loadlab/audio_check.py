"""Find stutter in the persona audio the mock AUT received, without listening to it.

    loadlab audio analyze --dir out/iso/<run>/audio

Works on what `loadlab aut --save-audio` captured (`aut/capture.py`). For each call:

1. **Playout.** Rebuild what a listener hears: a player that starts after a small buffer (`--buffer-ms`, 60) and plays
   frames back to back; when the next frame has not arrived when it is due, it plays silence until it does (an
   underrun). Written as `<session>.wav` to listen to.
2. **Dropouts inside speech**, of two kinds, each counted only when there is speech on both sides (40 ms before and
   after above -45 dBFS), so the pauses between sentences and turns are not counted:
   - `late`: an underrun, the audio arrived too late (a gap on the wire);
   - `silent`: the audio arrived in time but carries digital silence (samples within +-1) for at least 10 ms. Real
     speech never contains that, so it is audio the sender lost and replaced with silence (for example a LiveKit
     track or a sender filling in when its own source fell behind).
3. A summary per call and per run: dropouts per minute of speech, their total and longest durations, a histogram,
   and the five worst moments with their time in the WAV.

Limits: it cannot see audio that is distorted but not missing, and it cannot tell a hole mid-word from one between two
words when both sides are loud; reference alignment against the corpus clips (and PESQ) would. Calls with background
noise mixed in hide `silent` holes (the noise fills them); `late` holes are still found.
"""

from __future__ import annotations

import json
import wave
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np

from loadlab.aut.capture import ARRIVAL

WINDOW_S = 0.01
SPEECH_DBFS = -45.0
FLANK_S = 0.04
MIN_SILENT_HOLE_S = 0.01
SILENT_ABS = 1
BUCKETS_MS = (20, 50, 100, 300, 1000)


@dataclass
class Hole:
    kind: str  # late | silent
    at_s: float  # position in the playout
    ms: float


def load(directory: Path, session_id: str) -> tuple[int, np.ndarray, np.ndarray, np.ndarray]:
    meta = json.loads((directory / f"{session_id}.json").read_text())
    pcm = np.frombuffer((directory / f"{session_id}.pcm").read_bytes(), dtype="<i2")
    raw = (directory / f"{session_id}.arrivals").read_bytes()
    recs = [ARRIVAL.unpack_from(raw, i) for i in range(0, len(raw) - len(raw) % ARRIVAL.size, ARRIVAL.size)]
    arrivals = np.array([r[0] for r in recs], dtype=float)
    lengths = np.array([r[1] for r in recs], dtype=int)
    return int(meta["sample_rate"]), pcm, arrivals, lengths


def playout(
    pcm: np.ndarray, arrivals: np.ndarray, lengths: np.ndarray, rate: int, buffer_s: float = 0.06
) -> tuple[np.ndarray, list[tuple[int, int]]]:
    """What a listener hears, and where it ran dry: [(start sample, samples of silence), ...]."""
    if len(arrivals) == 0:
        return np.zeros(0, dtype="<i2"), []
    parts: list[np.ndarray] = []
    underruns: list[tuple[int, int]] = []
    cursor = arrivals[0] + buffer_s
    out_len = 0
    offset = 0
    for arrived, nbytes in zip(arrivals, lengths, strict=True):
        n = int(nbytes) // 2
        if arrived > cursor:
            gap = int(round((arrived - cursor) * rate))
            if gap > 0:
                underruns.append((out_len, gap))
                parts.append(np.zeros(gap, dtype="<i2"))
                out_len += gap
            cursor = arrived
        parts.append(pcm[offset : offset + n])
        offset += n
        out_len += n
        cursor += n / rate
    return np.concatenate(parts), underruns


def window_dbfs(x: np.ndarray, rate: int) -> np.ndarray:
    w = max(1, int(rate * WINDOW_S))
    n = len(x) // w
    if n == 0:
        return np.zeros(0)
    frames = x[: n * w].astype(np.float64).reshape(n, w) / 32768.0
    rms = np.sqrt(np.mean(frames * frames, axis=1))
    return 20.0 * np.log10(np.maximum(rms, 1e-10))


def _speech_at(db: np.ndarray, rate: int, start: int, end: int) -> bool:
    """Is there speech in samples [start, end)? Any 10 ms window in it above the speech level."""
    w = max(1, int(rate * WINDOW_S))
    a, b = max(0, start // w), min(len(db), max(start // w + 1, end // w))
    return bool(a < b and np.any(db[a:b] > SPEECH_DBFS))


def _inside_speech(db: np.ndarray, rate: int, start: int, length: int) -> bool:
    flank = int(rate * FLANK_S)
    return _speech_at(db, rate, start - flank, start) and _speech_at(
        db, rate, start + length, start + length + flank
    )


def silent_runs(x: np.ndarray, rate: int, exclude: list[tuple[int, int]]) -> list[tuple[int, int]]:
    """Runs of digital silence of at least MIN_SILENT_HOLE_S, outside the underruns we inserted ourselves."""
    quiet = np.abs(x.astype(np.int32)) <= SILENT_ABS
    for start, n in exclude:
        quiet[start : start + n] = False
    if not quiet.any():
        return []
    edges = np.diff(np.concatenate(([0], quiet.astype(np.int8), [0])))
    starts, ends = np.flatnonzero(edges == 1), np.flatnonzero(edges == -1)
    min_n = int(rate * MIN_SILENT_HOLE_S)
    return [(int(s), int(e - s)) for s, e in zip(starts, ends, strict=True) if e - s >= min_n]


def analyze_call(
    directory: Path, session_id: str, buffer_s: float = 0.06, write_wav: bool = True
) -> dict[str, Any]:
    rate, pcm, arrivals, lengths = load(directory, session_id)
    audio, underruns = playout(pcm, arrivals, lengths, rate, buffer_s)
    db = window_dbfs(audio, rate)
    speech_s = float(np.sum(db > SPEECH_DBFS)) * WINDOW_S
    holes: list[Hole] = []
    for start, n in underruns:
        if _inside_speech(db, rate, start, n):
            holes.append(Hole("late", start / rate, 1000.0 * n / rate))
    for start, n in silent_runs(audio, rate, underruns):
        if _inside_speech(db, rate, start, n):
            holes.append(Hole("silent", start / rate, 1000.0 * n / rate))
    if write_wav:
        with wave.open(str(directory / f"{session_id}.wav"), "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(rate)
            w.writeframes(audio.tobytes())
    late = [h for h in holes if h.kind == "late"]
    silent = [h for h in holes if h.kind == "silent"]
    return {
        "session_id": session_id,
        "sample_rate": rate,
        "duration_s": round(len(audio) / rate, 2),
        "speech_s": round(speech_s, 2),
        "underruns": {"count": len(underruns), "ms": round(1000.0 * sum(n for _, n in underruns) / rate, 1)},
        "dropouts": {
            "count": len(holes),
            "late": len(late),
            "silent": len(silent),
            "ms": round(sum(h.ms for h in holes), 1),
            "max_ms": round(max((h.ms for h in holes), default=0.0), 1),
            "per_speech_min": round(len(holes) / (speech_s / 60.0), 2) if speech_s > 0 else None,
            "histogram_ms": _histogram([h.ms for h in holes]),
        },
        "worst": [
            {"kind": h.kind, "at_s": round(h.at_s, 2), "ms": round(h.ms, 1)}
            for h in sorted(holes, key=lambda h: h.ms, reverse=True)[:5]
        ],
    }


def _histogram(values: list[float]) -> dict[str, int]:
    out: dict[str, int] = {}
    lo = 0
    for hi in BUCKETS_MS:
        out[f"{lo}-{hi}"] = sum(1 for v in values if lo <= v < hi)
        lo = hi
    out[f"{lo}+"] = sum(1 for v in values if v >= lo)
    return out


def analyze(directory: Path, buffer_s: float = 0.06, write_wav: bool = True) -> dict[str, Any]:
    sessions = sorted(p.stem for p in directory.glob("*.json"))
    calls = [analyze_call(directory, s, buffer_s, write_wav) for s in sessions]
    speech_min = sum(c["speech_s"] for c in calls) / 60.0
    rates = sorted(
        c["dropouts"]["per_speech_min"] for c in calls if c["dropouts"]["per_speech_min"] is not None
    )
    all_ms = [w["ms"] for c in calls for w in c["worst"]]

    def pct(q: float) -> float | None:
        return round(rates[int(q * (len(rates) - 1))], 2) if rates else None

    summary = {
        "calls": len(calls),
        "speech_min": round(speech_min, 2),
        "calls_with_dropouts": sum(1 for c in calls if c["dropouts"]["count"]),
        "dropouts": sum(c["dropouts"]["count"] for c in calls),
        "late": sum(c["dropouts"]["late"] for c in calls),
        "silent": sum(c["dropouts"]["silent"] for c in calls),
        "dropout_ms_total": round(sum(c["dropouts"]["ms"] for c in calls), 1),
        "per_speech_min": round(sum(c["dropouts"]["count"] for c in calls) / speech_min, 2)
        if speech_min
        else None,
        "per_call_rate_p50_p95": [pct(0.5), pct(0.95)],
        "longest_ms": max(all_ms, default=0.0),
        "histogram_ms": {
            k: sum(c["dropouts"]["histogram_ms"][k] for c in calls)
            for k in calls[0]["dropouts"]["histogram_ms"]
        }
        if calls
        else {},
        "buffer_ms": round(buffer_s * 1000),
    }
    result = {"summary": summary, "calls": calls}
    (directory.parent / "audio.json").write_text(json.dumps(result, indent=2))
    return result
