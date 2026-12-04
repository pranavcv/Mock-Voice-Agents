"""The speech corpus: real recorded utterances with transcripts, loaded once into memory.

`corpus/build.py` turns a dataset (DailyTalk by default) into a directory of pre-rendered clips plus
`manifest.json`. At runtime nothing is decoded or resampled: each server loads only the formats it serves (the mock
AUT needs PCM at its announced rates, the fake TTS needs MP3 and 24 kHz PCM) and slices bytes.

Two roles, one per DailyTalk speaker, so a recording sounds like two people:
- `aut`: what the agent under test says (mock AUT audio; fake STT text, since nva transcribes the AUT).
- `persona`: what nva's simulated caller says (fake LLM text; fake TTS audio).
"""

from __future__ import annotations

import bisect
import hashlib
import json
import random
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path

MANIFEST = "manifest.json"
MANIFEST_VERSION = 1


class Role(StrEnum):
    AUT = "aut"
    PERSONA = "persona"


class Bucket(StrEnum):
    SHORT = "short"  # < 2 s
    MEDIUM = "medium"  # 2-6 s
    LONG = "long"  # 6-15 s
    MONOLOGUE = "monologue"  # >= 15 s, consecutive turns joined: stresses buffers and the recorder


def bucket_for(seconds: float) -> Bucket:
    if seconds < 2.0:
        return Bucket.SHORT
    if seconds < 6.0:
        return Bucket.MEDIUM
    if seconds < 15.0:
        return Bucket.LONG
    return Bucket.MONOLOGUE


def pcm_key(rate: int) -> str:
    return f"pcm{rate}"


MP3_KEY = "mp3"
MP3_RATE = 24000  # what nva's OpenAI TTS client expects (livekit openai plugin SAMPLE_RATE)
MP3_BITRATE_KBPS = 64

_WS = re.compile(r"\s+")
_EDGE_PUNCT = re.compile(r"^[\W_]+|[\W_]+$")


def normalize_text(text: str) -> str:
    """Case, whitespace and leading/trailing punctuation do not matter when matching TTS input to a clip."""
    return _EDGE_PUNCT.sub("", _WS.sub(" ", text.strip().lower()))


def stable_index(key: str, n: int) -> int:
    """Same key, same choice, across processes and restarts (unlike hash())."""
    digest = hashlib.blake2b(key.encode("utf-8"), digest_size=8).digest()
    return int.from_bytes(digest, "big") % n


@dataclass(frozen=True, slots=True)
class Clip:
    id: str
    role: Role
    text: str
    duration_s: float
    bucket: Bucket
    files: Mapping[str, str] = field(default_factory=dict, compare=False)


class CorpusError(Exception):
    pass


class Corpus:
    def __init__(self, clips: Iterable[Clip], data: Mapping[tuple[str, str], bytes]) -> None:
        self._data = dict(data)
        self._by_role: dict[Role, list[Clip]] = {r: [] for r in Role}
        self._by_bucket: dict[tuple[Role, Bucket], list[Clip]] = {}
        self._by_text: dict[tuple[Role, str], Clip] = {}
        for clip in clips:
            self._by_role[clip.role].append(clip)
            self._by_bucket.setdefault((clip.role, clip.bucket), []).append(clip)
            self._by_text.setdefault((clip.role, normalize_text(clip.text)), clip)
        self._sorted: dict[Role, tuple[list[float], list[Clip]]] = {}
        for role, items in self._by_role.items():
            ordered = sorted(items, key=lambda c: (c.duration_s, c.id))
            self._sorted[role] = ([c.duration_s for c in ordered], ordered)

    @classmethod
    def load(cls, root: Path, formats: Mapping[Role, Iterable[str]]) -> Corpus:
        """Load the manifest and, for each role, only the file formats listed (e.g. {"aut": ["pcm16000"]})."""
        manifest_path = root / MANIFEST
        try:
            manifest = json.loads(manifest_path.read_text())
        except FileNotFoundError as exc:
            raise CorpusError(f"no {MANIFEST} in {root}: build the corpus first (corpus/build.py)") from exc
        if manifest.get("version") != MANIFEST_VERSION:
            raise CorpusError(f"{MANIFEST} version is not {MANIFEST_VERSION}: rebuild the corpus")

        wanted = {Role(role): set(keys) for role, keys in formats.items()}
        clips: list[Clip] = []
        data: dict[tuple[str, str], bytes] = {}
        for raw in manifest["clips"]:
            clip = Clip(
                id=raw["id"],
                role=Role(raw["role"]),
                text=raw["text"],
                duration_s=float(raw["durationS"]),
                bucket=Bucket(raw["bucket"]),
                files=raw["files"],
            )
            keys = wanted.get(clip.role)
            if keys is None:
                continue
            missing = keys - clip.files.keys()
            if missing:
                raise CorpusError(
                    f"clip {clip.id} has no {sorted(missing)}: rebuild the corpus with those formats"
                )
            for key in keys:
                data[(clip.id, key)] = (root / clip.files[key]).read_bytes()
            clips.append(clip)
        for role in wanted:
            if not any(c.role == role for c in clips):
                raise CorpusError(f"corpus has no {role} clips")
        return cls(clips, data)

    def clips(self, role: Role) -> list[Clip]:
        return list(self._by_role[role])

    def loaded_keys(self, clip: Clip) -> set[str]:
        """The formats of `clip` held in memory (a subset of `clip.files`)."""
        return {key for key in clip.files if (clip.id, key) in self._data}

    def audio(self, clip: Clip, key: str) -> bytes:
        try:
            return self._data[(clip.id, key)]
        except KeyError as exc:
            raise CorpusError(f"{key} was not loaded for {clip.role} clips") from exc

    def pick(self, role: Role, rng: random.Random, weights: Mapping[str, float] | None = None) -> Clip:
        """A random clip, first choosing a length bucket by weight among the buckets that have clips."""
        if weights:
            available = [
                (Bucket(b), w) for b, w in weights.items() if w > 0 and self._by_bucket.get((role, Bucket(b)))
            ]
            if available:
                buckets, ws = zip(*available, strict=True)
                bucket = rng.choices(buckets, weights=ws, k=1)[0]
                return rng.choice(self._by_bucket[(role, bucket)])
        return rng.choice(self._by_role[role])

    def by_text(self, role: Role, text: str) -> Clip | None:
        return self._by_text.get((role, normalize_text(text)))

    def nearest_duration(self, role: Role, seconds: float, key: str, spread: int = 5) -> Clip:
        """One of the `spread` clips closest in length to `seconds`, chosen deterministically by `key`."""
        durations, ordered = self._sorted[role]
        if not ordered:
            raise CorpusError(f"corpus has no {role} clips")
        i = bisect.bisect_left(durations, seconds)
        lo = max(0, i - spread // 2)
        hi = min(len(ordered), lo + spread)
        lo = max(0, hi - spread)
        window = ordered[lo:hi]
        return window[stable_index(key, len(window))]


# Speech rate used to guess how long a text takes to say: about 15 characters per second of conversational English.
CHARS_PER_SECOND = 15.0


def estimate_speech_s(text: str) -> float:
    return max(0.4, len(text.strip()) / CHARS_PER_SECOND)
