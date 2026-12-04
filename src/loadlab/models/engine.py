"""What every mock vendor shares: what the LLM says, what the TTS sounds like, and what the STT hears.

The vendor modules (`openai_api`, `deepgram`, `cartesia`, `smallest`) only translate wire formats; the behaviour
lives here, so a conversation sounds the same whichever vendor a caller or an agent is configured with.

- LLM: a recorded corpus line, so TTS has real speech for it. Who is talking picks the voice: a model whose name
  starts with `loadlab-agent` speaks as the agent (the mock agents use it), anything else as the simulated caller.
  After enough turns, and only when the request offers it, the reply calls the `end_call` tool.
- TTS: the corpus clip whose transcript is the text, or one about as long as the text takes to say, at the rate the
  caller asked for (resampled once and cached).
- STT: what was actually said. Every TTS records its text and length here; a transcription takes the recent
  utterance closest in length. Without one close enough it falls back to a corpus line of that length.
  ponytail: matching is by length within one process, so with many calls at once two similar-length lines can swap;
  the fix would be a watermark in the audio.
"""

from __future__ import annotations

import hashlib
import json
import random
import threading
import time
from collections import OrderedDict, deque
from dataclasses import dataclass, field
from typing import Any

import lameenc
import numpy as np
import soxr

from loadlab.corpus import (
    MP3_BITRATE_KBPS,
    MP3_KEY,
    MP3_RATE,
    Clip,
    Corpus,
    Role,
    estimate_speech_s,
    normalize_text,
    pcm_key,
    stable_index,
)
from loadlab.models.profiles import ModelProfile, ProfileBook

AGENT_MODEL_PREFIX = "loadlab-agent"
END_CALL = "end_call"
GOODBYES = (
    "Okay, thank you. Bye.",
    "Alright, thanks for your help. Goodbye.",
    "Fine, I'll leave it there. Bye.",
)
OUTCOMES = {
    True: "The caller explained the request and the agent resolved it, so the caller ended the call satisfied.",
    False: "The caller explained the request but the agent could not resolve it, so the caller ended the call.",
}
#: Shorter than this is a cough or a click, not words.
MIN_STT_AUDIO_S = 0.25
#: How long a spoken line waits to be heard before it is forgotten.
SPOKEN_TTL_S = 120.0
SPOKEN_MAX = 4000
#: Rendered audio kept for reuse; a few MB a hundred entries.
AUDIO_CACHE_MAX = 2000


class Lru[K, V]:
    def __init__(self, size: int) -> None:
        self._size = size
        self._items: OrderedDict[K, V] = OrderedDict()

    def get(self, key: K) -> V | None:
        value = self._items.get(key)
        if value is not None:
            self._items.move_to_end(key)
        return value

    def __setitem__(self, key: K, value: V) -> None:
        self._items[key] = value
        self._items.move_to_end(key)
        while len(self._items) > self._size:
            self._items.popitem(last=False)


def role_for_model(model: object) -> Role:
    return Role.AUT if isinstance(model, str) and model.startswith(AGENT_MODEL_PREFIX) else Role.PERSONA


def request_rng(body: dict[str, Any]) -> random.Random:
    digest = hashlib.blake2b(
        json.dumps([body.get("model"), body.get("messages")], sort_keys=True, default=str).encode(),
        digest_size=8,
    ).digest()
    return random.Random(int.from_bytes(digest, "big"))


def content_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return " ".join(str(part.get("text", "")) for part in content if isinstance(part, dict))
    return ""


def assistant_turns(messages: list[dict[str, Any]]) -> int:
    return sum(1 for m in messages if m.get("role") == "assistant" and content_text(m.get("content")).strip())


def tool_names(tools: Any) -> set[str]:
    names = set()
    for tool in tools or []:
        if not isinstance(tool, dict):
            continue
        fn = tool.get("function", tool)  # chat completions nest it; the responses API does not
        if isinstance(fn, dict) and isinstance(fn.get("name"), str):
            names.add(fn["name"])
    return names


def prompt_tokens(messages: list[dict[str, Any]]) -> int:
    return max(1, sum(len(content_text(m.get("content"))) for m in messages) // 4)


def words(text: str) -> list[str]:
    """Text as stream tokens: each word with the space after it."""
    parts = text.split(" ")
    return [w + (" " if i < len(parts) - 1 else "") for i, w in enumerate(parts) if w]


@dataclass(frozen=True, slots=True)
class Reply:
    text: str
    end_call: dict[str, Any] | None = None


@dataclass(slots=True)
class _Spoken:
    text: str
    seconds: float
    at: float
    heard: bool = False


@dataclass
class SpokenLog:
    """Recent TTS output, so STT can return the words that were really said."""

    ttl_s: float = SPOKEN_TTL_S
    clock: Any = time.monotonic
    _items: deque[_Spoken] = field(default_factory=lambda: deque(maxlen=SPOKEN_MAX))
    _lock: threading.Lock = field(default_factory=threading.Lock)

    def add(self, text: str, seconds: float, *, once: bool = False) -> None:
        """Record a line. `once`: not if the same line is already waiting to be heard (an LLM reply now
        being spoken was recorded when the LLM said it)."""
        text = text.strip()
        if not text:
            return
        with self._lock:
            if once and any(not i.heard and i.text == text for i in self._items):
                return
            self._items.append(_Spoken(text, seconds, self.clock()))

    def started(self, seconds: float) -> str | None:
        """For an interim: the newest unheard line at least about `seconds` long, which speech this long
        could be the start of."""
        with self._lock:
            for item in reversed(self._items):
                if not item.heard and item.seconds >= seconds * 0.8:
                    return item.text
        return None

    def match(self, seconds: float, *, take: bool) -> str | None:
        """The unheard line closest in length to `seconds`, if one is close enough. `take` marks it heard."""
        now = self.clock()
        best: _Spoken | None = None
        best_err = float("inf")
        with self._lock:
            while self._items and now - self._items[0].at > self.ttl_s:
                self._items.popleft()
            for item in self._items:
                if item.heard:
                    continue
                err = abs(item.seconds - seconds)
                # A VAD segment carries some lead-in and hangover, and a streaming STT drops trailing quiet.
                if err <= 0.6 + 0.35 * item.seconds and err < best_err:
                    best, best_err = item, err
            if best is None:
                return None
            if take:
                best.heard = True
            return best.text


@dataclass(frozen=True, slots=True)
class Utterance:
    """Audio for one TTS request: a whole clip, or the part of a clip one sentence of a longer reply takes."""

    clip: Clip
    start: float = 0.0  # fraction of the clip
    end: float = 1.0

    @property
    def seconds(self) -> float:
        return self.clip.duration_s * (self.end - self.start)

    @property
    def whole(self) -> bool:
        return self.start == 0.0 and self.end == 1.0


class Engine:
    def __init__(
        self, corpus: Corpus, book: ProfileBook | None = None, spoken: SpokenLog | None = None
    ) -> None:
        self.corpus = corpus
        self.book = book or ProfileBook({})
        self.spoken = spoken or SpokenLog()
        self._pcm: Lru[tuple[str, float, float, int], bytes] = Lru(AUDIO_CACHE_MAX)
        self._mp3: Lru[tuple[str, float, float], bytes] = Lru(AUDIO_CACHE_MAX)
        #: Replies the LLM gave lately, so TTS can find the clip a single sentence of one belongs to.
        self._replies: deque[tuple[str, Clip]] = deque(maxlen=SPOKEN_MAX)
        self._lock = threading.Lock()

    def profile(self, model: object) -> ModelProfile:
        return self.book.for_model(model)

    # --- LLM ------------------------------------------------------------------------------------------------

    def reply(self, body: dict[str, Any], rng: random.Random, tools: Any = None) -> Reply:
        messages = [m for m in body.get("messages") or [] if isinstance(m, dict)]
        last = messages[-1] if messages else {}
        if last.get("role") == "tool" and "call ended" in content_text(last.get("content")).lower():
            return Reply("")  # end_call accepted; nothing more to say
        profile = self.profile(body.get("model"))
        role = role_for_model(body.get("model"))
        offered = tool_names(body.get("tools") if tools is None else tools)
        if (
            END_CALL in offered
            and assistant_turns(messages) >= profile.end_call_after_turns
            and rng.random() < profile.end_call_p
        ):
            goal = rng.random() < profile.goal_achieved_p
            return Reply(rng.choice(GOODBYES), {"outcome": OUTCOMES[goal], "goal_achieved": goal})
        clip = self.corpus.pick(role, rng, profile.reply_buckets)
        # Heard as one stretch of speech however the caller splits it into TTS requests, so it is
        # registered whole, here, rather than sentence by sentence in `speak`.
        self.spoken.add(clip.text, clip.duration_s)
        with self._lock:
            self._replies.append((normalize_text(clip.text), clip))
        return Reply(clip.text)

    # --- TTS ------------------------------------------------------------------------------------------------

    def _part_of_reply(self, text: str) -> Utterance | None:
        part = normalize_text(text)
        if not part:
            return None
        with self._lock:
            replies = list(reversed(self._replies))
        for line, clip in replies:
            at = line.find(part)
            if at >= 0:
                return Utterance(clip, at / len(line), (at + len(part)) / len(line))
        return None

    def speak(self, text: str, voice: Role = Role.PERSONA) -> Utterance:
        """The audio that says `text`.

        A recent LLM reply, or a sentence of one, is that reply's own clip (or the matching stretch of it) and was
        registered for STT when the LLM said it. Any other text gets a clip of about its length and is registered
        here, so the other side's STT still hears these words.
        """
        for role in (Role.AUT, Role.PERSONA):
            clip = self.corpus.by_text(role, text)
            if clip is not None:
                self.spoken.add(clip.text, clip.duration_s, once=True)
                return Utterance(clip)
        part = self._part_of_reply(text)
        if part is not None:
            return part
        clip = self.corpus.nearest_duration(voice, estimate_speech_s(text), key=text)
        self.spoken.add(text, clip.duration_s)
        return Utterance(clip)

    def pcm(self, utt: Utterance, rate: int) -> bytes:
        """s16le mono at `rate`, cut to the utterance; resampled from the 24 kHz rendering when needed, once."""
        key = (utt.clip.id, utt.start, utt.end, rate)
        cached = self._pcm.get(key)
        if cached is not None:
            return cached
        source_rate = rate if pcm_key(rate) in self._loaded(utt.clip) else MP3_RATE
        full = self.corpus.audio(utt.clip, pcm_key(source_rate))
        samples = len(full) // 2
        a, b = int(samples * utt.start), int(samples * utt.end)
        pcm = full[a * 2 : b * 2]
        if source_rate != rate:
            out = soxr.resample(
                np.frombuffer(pcm, dtype="<i2").astype(np.float32), source_rate, rate, quality="HQ"
            )
            pcm = np.clip(out, -32768, 32767).astype("<i2").tobytes()
        self._pcm[key] = pcm
        return pcm

    def mp3(self, utt: Utterance) -> bytes:
        if utt.whole and MP3_KEY in self._loaded(utt.clip):
            return self.corpus.audio(utt.clip, MP3_KEY)
        key = (utt.clip.id, utt.start, utt.end)
        cached = self._mp3.get(key)
        if cached is None:
            encoder = lameenc.Encoder()
            encoder.set_bit_rate(MP3_BITRATE_KBPS)
            encoder.set_in_sample_rate(MP3_RATE)
            encoder.set_channels(1)
            encoder.set_quality(2)
            cached = bytes(encoder.encode(self.pcm(utt, MP3_RATE)) + encoder.flush())
            self._mp3[key] = cached
        return cached

    def _loaded(self, clip: Clip) -> set[str]:
        return self.corpus.loaded_keys(clip)

    # --- STT ------------------------------------------------------------------------------------------------

    def hear(self, seconds: float, key: str) -> str:
        """The words in `seconds` of finished speech: the line that was said, used up once heard."""
        if seconds < MIN_STT_AUDIO_S:
            return ""
        said = self.spoken.match(seconds, take=True)
        if said is not None:
            return said
        return self.corpus.nearest_duration(Role.AUT, seconds, key=f"{key}:{stable_index(key, 1000)}").text

    def hearing(self, seconds: float) -> str:
        """An interim: the first words of the line being said, as far as `seconds` of it go."""
        line = self.spoken.started(seconds)
        if not line:
            return ""
        words = line.split()
        clip_s = estimate_speech_s(line)
        return " ".join(words[: max(1, min(len(words), round(len(words) * seconds / clip_s)))])
