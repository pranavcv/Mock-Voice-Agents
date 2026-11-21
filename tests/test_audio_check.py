from __future__ import annotations

import json
from pathlib import Path

import numpy as np

from loadlab.audio_check import analyze, playout
from loadlab.aut.capture import UplinkCapture

RATE = 16000
FRAME = 320  # 20 ms


def speech_frame(rng: np.random.Generator) -> bytes:
    return (rng.normal(0, 3000, FRAME)).astype("<i2").tobytes()


def quiet_frame() -> bytes:
    return np.zeros(FRAME, dtype="<i2").tobytes()


def capture_call(tmp: Path, frames: list[tuple[float, bytes]]) -> Path:
    cap = UplinkCapture(tmp, "s1", RATE, 0.0)
    for at, data in frames:
        cap.write(at, data)
    cap.close()
    assert json.loads((tmp / "s1.json").read_text())["frames"] == len(frames)
    return tmp


def test_playout_inserts_silence_only_when_a_frame_is_late() -> None:
    pcm = np.ones(FRAME * 3, dtype="<i2")
    arrivals = np.array([0.0, 0.02, 0.30])  # the third is 200 ms later than due (0.06 buffer + 0.04)
    audio, underruns = playout(pcm, arrivals, np.array([FRAME * 2] * 3), RATE, buffer_s=0.06)
    assert len(underruns) == 1
    start, n = underruns[0]
    assert start == FRAME * 2 and abs(n / RATE - 0.20) < 0.002
    assert len(audio) == FRAME * 3 + n


def test_dropouts_inside_speech_are_found_and_pauses_are_not(tmp_path: Path) -> None:
    rng = np.random.default_rng(1)
    frames: list[tuple[float, bytes]] = []
    t = 0.0
    for _ in range(50):  # 1 s of speech, on time
        frames.append((t, speech_frame(rng)))
        t += 0.02
    t += 0.15  # 150 ms late, mid-speech: a `late` dropout
    for _ in range(25):
        frames.append((t, speech_frame(rng)))
        t += 0.02
    frames.append((t, quiet_frame()))  # 20 ms of digital silence mid-speech: a `silent` dropout
    t += 0.02
    for _ in range(25):
        frames.append((t, speech_frame(rng)))
        t += 0.02
    for _ in range(10):  # a real pause: quiet frames, then nothing for 250 ms, then speech again
        frames.append((t, quiet_frame()))
        t += 0.02
    t += 0.25
    for _ in range(25):
        frames.append((t, speech_frame(rng)))
        t += 0.02
    result = analyze(capture_call(tmp_path / "audio", frames), write_wav=True)

    call = result["calls"][0]
    assert call["dropouts"]["late"] == 1 and call["dropouts"]["silent"] == 1
    assert call["underruns"]["count"] == 2  # the pause underran too, but it is not inside speech
    late = next(w for w in call["worst"] if w["kind"] == "late")
    assert abs(late["ms"] - 90) < 5  # 150 ms late, minus the 60 ms the playout buffer absorbs
    assert (tmp_path / "audio" / "s1.wav").exists() and (tmp_path / "audio.json").exists()
    assert result["summary"]["calls_with_dropouts"] == 1
