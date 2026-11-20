"""Small PCM helpers. Everything in loadlab is mono signed 16-bit little-endian PCM unless a name says otherwise."""

from __future__ import annotations

import io
import math
import wave

import numpy as np

SILENCE_DBFS = -100.0
BYTES_PER_SAMPLE = 2


def to_array(pcm: bytes) -> np.ndarray:
    usable = len(pcm) - (len(pcm) % BYTES_PER_SAMPLE)
    return np.frombuffer(pcm[:usable], dtype="<i2")


def rms_dbfs(pcm: bytes) -> float:
    """Level of a PCM chunk in dBFS; digital silence is SILENCE_DBFS rather than -inf."""
    samples = to_array(pcm)
    if samples.size == 0:
        return SILENCE_DBFS
    rms = float(np.sqrt(np.mean(np.square(samples.astype(np.float64)))))
    if rms <= 0.0:
        return SILENCE_DBFS
    return max(SILENCE_DBFS, 20.0 * math.log10(rms / 32768.0))


def duration_s(pcm_len: int, sample_rate: int) -> float:
    return pcm_len / (BYTES_PER_SAMPLE * sample_rate)


def frame_bytes(sample_rate: int, frame_ms: float) -> int:
    """Bytes in one frame of `frame_ms`, rounded down to whole samples."""
    return int(sample_rate * frame_ms / 1000.0) * BYTES_PER_SAMPLE


def silence(sample_rate: int, ms: float) -> bytes:
    return bytes(frame_bytes(sample_rate, ms))


def wav_bytes(pcm: bytes, sample_rate: int) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(BYTES_PER_SAMPLE)
        w.setframerate(sample_rate)
        w.writeframes(pcm)
    return buf.getvalue()


def wav_duration_s(data: bytes) -> float | None:
    """Duration of a WAV file's audio, or None if it is not a WAV this module can read."""
    try:
        with wave.open(io.BytesIO(data), "rb") as w:
            rate = w.getframerate()
            return w.getnframes() / rate if rate else None
    except (wave.Error, EOFError):
        return None
