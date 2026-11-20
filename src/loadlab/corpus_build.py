"""Build the speech corpus: pre-rendered clips + manifest.json, so the servers never decode or resample at call time.

    loadlab corpus build --source dailytalk --input raw/dailytalk --out corpus-data
    loadlab corpus build --source generic   --input raw/my-wavs   --out corpus-data
    loadlab corpus build --source synthetic --out corpus-data        # tests/CI only: NOT speech

Sources:
- `dailytalk` (default; CC-BY-SA 4.0, https://github.com/keonlee9420/DailyTalk): `metadata.json`
  (`{dialog: {utt: {speaker, text, ...}}}`) and `data/**/{utt}_{speaker}_d{dialog}.wav`. Speaker 0 becomes the AUT
  voice, speaker 1 the persona voice (`--aut-speaker` swaps them), so the stereo recording sounds like two people.
- `generic`: `**/*.wav`, each with a transcript beside it (`x.txt`, `x.lab` or `x.normalized.txt`); the speaker is the
  wav's parent directory. Speakers are split alternately between the two roles. LibriTTS-R fits this layout.
- `librispeech`: `**/*.trans.txt` + `*.flac` (needs ffmpeg). Read speech, CC BY 4.0, direct download.
- `synthetic`: harmonic tones with a syllable envelope. Exercises the plumbing only: nva's Silero VAD is trained on
  speech and may not trigger on it.

Per clip: down-mix, trim leading/trailing silence (keep 50 ms), normalise to -20 dBFS RMS (peaks capped at -1 dBFS),
render s16le PCM at 8/16/24/48 kHz and a 24 kHz 64 kbps MP3. "Monologues" (one speaker's turns from one dialog joined
with 300 ms pauses, 15-40 s) stress the buffers and the recorder.

The audio is never committed: build it once, store it in a bucket, mount it into the containers.
"""

from __future__ import annotations

import json
import math
import random
import shutil
import subprocess
import wave
from collections import defaultdict
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from functools import partial
from pathlib import Path

import lameenc
import numpy as np
import soxr

from loadlab.corpus import (
    MANIFEST,
    MANIFEST_VERSION,
    MP3_BITRATE_KBPS,
    MP3_KEY,
    MP3_RATE,
    Bucket,
    Role,
    bucket_for,
    pcm_key,
)

RATES = (8000, 16000, 24000, 48000)
TARGET_DBFS = -20.0
PEAK_DBFS = -1.0
MIN_CLIP_S = 0.5
MAX_CLIP_S = 15.0
MONOLOGUE_S = (15.0, 40.0)
PAUSE_S = 0.3
TRIM_PAD_S = 0.05

CREDITS = {
    "dailytalk": "DailyTalk: Keon Lee et al., ICASSP 2023, https://github.com/keonlee9420/DailyTalk, CC BY-SA 4.0 "
    "(https://creativecommons.org/licenses/by-sa/4.0/).",
    "librispeech": "LibriSpeech: Panayotov et al., ICASSP 2015, https://www.openslr.org/12, CC BY 4.0 "
    "(https://creativecommons.org/licenses/by/4.0/).",
    "generic": "Your own recordings: check their licence before sharing this corpus.",
    "synthetic": "Generated tones; no third-party audio.",
}
ATTRIBUTION = """Audio and transcripts derived from: {credit}
Changes: trimmed, loudness-normalised, resampled, MP3-encoded, some utterances concatenated.
For internal load testing; do not redistribute outside the source's licence.
"""


@dataclass(frozen=True, slots=True)
class Ref:
    """One utterance, not yet decoded: sources list these cheaply, and only the sampled ones are loaded."""

    speaker: str
    dialog: str
    order: int
    text: str
    load: Callable[[], tuple[np.ndarray, int]]  # float32 mono in [-1, 1], sample rate


@dataclass(frozen=True, slots=True)
class Clean:
    text: str
    audio: np.ndarray
    rate: int


# --- reading --------------------------------------------------------------------------------------------------


def read_wav(path: Path) -> tuple[np.ndarray, int]:
    with wave.open(str(path), "rb") as w:
        rate = w.getframerate()
        channels = w.getnchannels()
        width = w.getsampwidth()
        raw = w.readframes(w.getnframes())
    if width != 2:
        raise ValueError(f"{path.name}: only 16-bit WAV is supported")
    samples = np.frombuffer(raw, dtype="<i2").astype(np.float32) / 32768.0
    if channels > 1:
        samples = samples.reshape(-1, channels).mean(axis=1)
    return samples, rate


def dailytalk(root: Path) -> list[Ref]:
    if not (root / "metadata.json").exists() and (root / "dailytalk" / "metadata.json").exists():
        root = root / "dailytalk"
    meta = json.loads((root / "metadata.json").read_text())
    wavs = {p.stem: p for p in (root / "data").rglob("*.wav")}
    refs: list[Ref] = []
    for dialog, turns in meta.items():
        for utt, info in turns.items():
            path = wavs.get(f"{utt}_{info['speaker']}_d{dialog}")
            text = str(info.get("text") or "").strip()
            if path is not None and text:
                refs.append(Ref(str(info["speaker"]), str(dialog), int(utt), text, partial(read_wav, path)))
    return refs


def _transcript_for(wav: Path) -> str | None:
    for suffix in (".normalized.txt", ".txt", ".lab"):
        candidate = wav.with_name(wav.stem + suffix)
        if candidate.exists():
            return candidate.read_text().strip() or None
    return None


def generic(root: Path) -> list[Ref]:
    refs: list[Ref] = []
    for order, path in enumerate(sorted(root.rglob("*.wav"))):
        text = _transcript_for(path)
        if text:
            refs.append(Ref(path.parent.name, path.parent.name, order, text, partial(read_wav, path)))
    return refs


def read_with_ffmpeg(path: Path) -> tuple[np.ndarray, int]:
    """Any format ffmpeg reads (FLAC, MP3, ...), as 16 kHz mono float32."""
    ffmpeg = shutil.which("ffmpeg")
    if ffmpeg is None:
        raise SystemExit(f"{path.suffix} input needs ffmpeg on PATH")
    pcm = subprocess.run(
        [ffmpeg, "-loglevel", "error", "-i", str(path), "-f", "s16le", "-ac", "1", "-ar", "16000", "pipe:1"],
        capture_output=True,
        check=True,
    ).stdout
    return np.frombuffer(pcm, dtype="<i2").astype(np.float32) / 32768.0, 16000


def librispeech(root: Path) -> list[Ref]:
    """LibriSpeech / Mini LibriSpeech (CC BY 4.0, https://www.openslr.org/12 and /31): `<spk>/<chapter>/*.flac`
    with one `<spk>-<chapter>.trans.txt` per chapter (`<utt-id> <TEXT>` lines). Read audiobook speech, not
    dialogue, but a direct HTTP download: the quickest real speech for a local end-to-end run."""
    refs: list[Ref] = []
    for trans in sorted(root.rglob("*.trans.txt")):
        for order, line in enumerate(trans.read_text().splitlines()):
            utt, _, text = line.partition(" ")
            flac = trans.with_name(f"{utt}.flac")
            if text and flac.exists():
                speaker = utt.split("-")[0]
                # LibriSpeech transcripts are upper case without punctuation.
                refs.append(
                    Ref(
                        speaker,
                        trans.parent.name,
                        order,
                        text.capitalize() + ".",
                        partial(read_with_ffmpeg, flac),
                    )
                )
    return refs


SYNTHETIC_LINES = (
    "Hello, thanks for calling, how can I help you today?",
    "I would like to check the status of my order.",
    "Sure, can I have your order number please?",
    "It is A one zero four two.",
    "Thanks, one moment while I look that up.",
    "Your order shipped yesterday and should arrive on Thursday.",
    "Great, can I change the delivery address?",
    "I'm afraid that is not possible once it has shipped.",
    "Okay, is there anything else you can do?",
    "I can ask the courier to hold it at the depot for you.",
    "Yes please, that would be helpful.",
    "Done. You will get a text with the pickup details.",
)


def _synthetic_audio(text: str, f0: float, seed: int) -> tuple[np.ndarray, int]:
    rng = np.random.default_rng(seed)
    rate = 16000
    seconds = max(0.6, len(text) / 15.0 * float(rng.uniform(0.8, 1.2)))
    t = np.arange(int(seconds * rate)) / rate
    pitch = f0 * (1 + 0.05 * np.sin(2 * math.pi * 0.7 * t))
    phase = 2 * math.pi * np.cumsum(pitch) / rate
    voice = sum(np.sin(k * phase) / k for k in range(1, 6))
    syllables = np.clip(np.sin(2 * math.pi * 4.0 * t + float(rng.uniform(0, 6))), 0, None) ** 0.6
    return (voice * syllables * 0.3).astype(np.float32), rate


def synthetic(per_speaker: int = 60) -> list[Ref]:
    """Harmonic 'voiced' bursts with a ~4 Hz syllable envelope. Exercises the plumbing; it is not speech."""
    refs: list[Ref] = []
    for speaker, f0 in (("0", 120.0), ("1", 210.0)):
        for i in range(per_speaker):
            text = SYNTHETIC_LINES[(i + int(speaker)) % len(SYNTHETIC_LINES)]
            refs.append(
                Ref(
                    speaker,
                    f"syn{i // 6}",
                    i,
                    text,
                    partial(_synthetic_audio, text, f0, i * 2 + int(speaker)),
                )
            )
    return refs


# --- processing -----------------------------------------------------------------------------------------------


def _dbfs(x: np.ndarray) -> float:
    rms = float(np.sqrt(np.mean(np.square(x, dtype=np.float64)))) if x.size else 0.0
    return 20 * math.log10(rms) if rms > 0 else -120.0


def trim(audio: np.ndarray, rate: int, floor_db: float = 40.0) -> np.ndarray:
    """Cut leading/trailing parts more than `floor_db` below the loudest 10 ms window, keeping a little padding."""
    win = max(1, rate // 100)
    n = audio.size // win
    if n == 0:
        return audio
    frames = audio[: n * win].reshape(n, win)
    levels = 10 * np.log10(np.mean(np.square(frames, dtype=np.float64), axis=1) + 1e-12)
    loud = np.nonzero(levels > levels.max() - floor_db)[0]
    if loud.size == 0:
        return audio[:0]
    pad = int(TRIM_PAD_S * rate)
    return audio[max(0, loud[0] * win - pad) : min(audio.size, (loud[-1] + 1) * win + pad)]


def normalize(audio: np.ndarray) -> np.ndarray:
    gain = 10 ** ((TARGET_DBFS - _dbfs(audio)) / 20)
    peak = float(np.max(np.abs(audio))) * gain if audio.size else 0.0
    limit = 10 ** (PEAK_DBFS / 20)
    if peak > limit:
        gain *= limit / peak
    return (audio * gain).astype(np.float32)


def to_pcm(audio: np.ndarray, src_rate: int, dst_rate: int) -> bytes:
    resampled = audio if src_rate == dst_rate else soxr.resample(audio, src_rate, dst_rate, quality="HQ")
    return (np.clip(resampled, -1.0, 1.0) * 32767.0).astype("<i2").tobytes()


def to_mp3(pcm24k: bytes) -> bytes:
    encoder = lameenc.Encoder()
    encoder.set_bit_rate(MP3_BITRATE_KBPS)
    encoder.set_in_sample_rate(MP3_RATE)
    encoder.set_channels(1)
    encoder.set_quality(2)
    return bytes(encoder.encode(pcm24k) + encoder.flush())


def clean(ref: Ref) -> Clean | None:
    """Trim and normalise one utterance, or None if it is too short or too long once trimmed."""
    audio, rate = ref.load()
    audio = normalize(trim(audio, rate))
    seconds = audio.size / rate
    if not MIN_CLIP_S <= seconds <= MAX_CLIP_S:
        return None
    return Clean(ref.text, audio, rate)


def monologue(group: list[Ref], target_s: float) -> Clean | None:
    """One speaker's turns from one dialog, in order, joined with short pauses until `target_s`."""
    parts: list[np.ndarray] = []
    texts: list[str] = []
    rate = 0
    total = 0.0
    for ref in sorted(group, key=lambda r: r.order):
        c = clean(ref)
        if c is None or (rate and c.rate != rate):
            continue
        rate = c.rate
        parts.extend([c.audio, np.zeros(int(PAUSE_S * rate), dtype=np.float32)])
        texts.append(c.text)
        total += c.audio.size / rate + PAUSE_S
        if total >= target_s:
            break
    if total < MONOLOGUE_S[0]:
        return None
    return Clean(" ".join(texts), np.concatenate(parts), rate)


def _select(pool: list[Ref], rng: random.Random, singles: int, monologues: int) -> Iterator[Clean]:
    rng.shuffle(pool)
    taken = 0
    for ref in pool:
        if taken >= singles:
            break
        c = clean(ref)
        if c is not None:
            taken += 1
            yield c
    groups: dict[str, list[Ref]] = defaultdict(list)
    for ref in pool:
        groups[ref.dialog].append(ref)
    candidates = [g for g in groups.values() if len(g) >= 3]
    rng.shuffle(candidates)
    made = 0
    for group in candidates:
        if made >= monologues:
            break
        c = monologue(group, rng.uniform(*MONOLOGUE_S))
        if c is not None:
            made += 1
            yield c


def build(
    refs: list[Ref],
    out: Path,
    *,
    source: str,
    aut_speakers: set[str] | None = None,
    max_per_role: int = 800,
    monologue_share: float = 0.05,
    seed: int = 1,
) -> dict[str, int]:
    """Sample, process and write clips for both roles; returns clip counts per role and bucket."""
    if not refs:
        raise SystemExit("no utterances found: check --source and --input")
    rng = random.Random(seed)
    speakers = sorted({r.speaker for r in refs})
    if aut_speakers is None:
        aut_speakers = set(speakers[0::2])
    role_of = {s: (Role.AUT if s in aut_speakers else Role.PERSONA) for s in speakers}
    if len(set(role_of.values())) < 2:
        raise SystemExit("need at least one speaker per role: check --aut-speaker")

    clips: list[dict[str, object]] = []
    counts: dict[str, int] = defaultdict(int)
    n_mono = int(max_per_role * monologue_share)
    for role in Role:
        pool = [r for r in refs if role_of[r.speaker] == role]
        (out / role.value).mkdir(parents=True, exist_ok=True)
        for i, c in enumerate(_select(pool, rng, max_per_role - n_mono, n_mono)):
            clip_id = f"{role.value}-{i:05d}"
            files: dict[str, str] = {}
            for rate in RATES:
                rel = f"{role.value}/{clip_id}.{rate}.pcm"
                (out / rel).write_bytes(to_pcm(c.audio, c.rate, rate))
                files[pcm_key(rate)] = rel
            if role == Role.PERSONA:
                rel = f"{role.value}/{clip_id}.mp3"
                (out / rel).write_bytes(to_mp3((out / files[pcm_key(MP3_RATE)]).read_bytes()))
                files[MP3_KEY] = rel
            seconds = round(c.audio.size / c.rate, 3)
            bucket: Bucket = bucket_for(seconds)
            clips.append(
                {
                    "id": clip_id,
                    "role": role.value,
                    "text": c.text,
                    "durationS": seconds,
                    "bucket": bucket.value,
                    "files": files,
                }
            )
            counts[f"{role.value}.{bucket.value}"] += 1
    manifest = {"version": MANIFEST_VERSION, "source": source, "rates": list(RATES), "clips": clips}
    (out / MANIFEST).write_text(json.dumps(manifest, indent=1))
    (out / "ATTRIBUTION.txt").write_text(ATTRIBUTION.format(credit=CREDITS.get(source, source)))
    return dict(counts)
