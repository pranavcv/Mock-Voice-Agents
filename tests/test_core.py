from __future__ import annotations

import asyncio
import json
import math
import random
import statistics
import time
from pathlib import Path

import numpy as np
import pytest
from pydantic import ValidationError

from loadlab import corpus_build as cb
from loadlab.audio import rms_dbfs, wav_bytes, wav_duration_s
from loadlab.aut.pacer import Downlink
from loadlab.corpus import MANIFEST, Bucket, Corpus, CorpusError, Role, bucket_for, normalize_text, pcm_key
from loadlab.dist import LogNormal
from loadlab.vad import EnergyVad, VadEvent

RATE = 16000


def tone(seconds: float, amp: float = 0.3, hz: float = 220.0) -> bytes:
    t = np.arange(int(seconds * RATE)) / RATE
    return (np.sin(2 * math.pi * hz * t) * amp * 32767).astype("<i2").tobytes()


def noise(seconds: float, dbfs: float, seed: int = 0) -> bytes:
    amp = 10 ** (dbfs / 20) * 32767
    return (
        (np.random.default_rng(seed).normal(0, amp, int(seconds * RATE)))
        .clip(-32767, 32767)
        .astype("<i2")
        .tobytes()
    )


# --- dist -----------------------------------------------------------------------------------------------------


def test_lognormal_matches_median_and_p95() -> None:
    d = LogNormal(median_ms=500, p95_ms=1500)
    rng = random.Random(1)
    samples = sorted(d.sample_ms(rng) for _ in range(20000))
    assert statistics.median(samples) == pytest.approx(500, rel=0.05)
    assert samples[int(0.95 * len(samples))] == pytest.approx(1500, rel=0.08)


def test_lognormal_caps_and_validates() -> None:
    capped = LogNormal(median_ms=100, p95_ms=1000, max_ms=200)
    assert max(capped.sample_ms(random.Random(i)) for i in range(500)) <= 200
    assert LogNormal(median_ms=0, p95_ms=0).sample_s(random.Random()) == 0
    with pytest.raises(ValidationError):
        LogNormal(median_ms=100, p95_ms=50)


# --- audio + vad ----------------------------------------------------------------------------------------------


def test_wav_round_trip_and_levels() -> None:
    pcm = tone(0.5)
    assert wav_duration_s(wav_bytes(pcm, RATE)) == pytest.approx(0.5)
    assert wav_duration_s(b"not a wav") is None
    assert rms_dbfs(bytes(640)) == -100.0
    assert -14 < rms_dbfs(tone(0.1)) < -12  # 0.3 amplitude sine is about -13.5 dBFS


def test_vad_detects_speech_after_silence_and_endpoints() -> None:
    vad = EnergyVad(RATE, start_ms=100, end_ms=400)
    assert vad.push(bytes(RATE)) == []  # 0.5 s of digital silence
    assert vad.push(tone(0.3)) == [VadEvent.START]
    assert vad.push(bytes(int(0.3 * RATE) * 2)) == []  # 300 ms of silence: not yet
    assert vad.push(bytes(int(0.2 * RATE) * 2)) == [VadEvent.END]


def test_vad_ignores_steady_noise_but_hears_speech_over_it() -> None:
    vad = EnergyVad(RATE, start_ms=100, end_ms=400)
    assert vad.push(noise(3.0, -40)) == []  # a noise bed above min_dbfs becomes the floor
    mixed = (
        np.frombuffer(noise(0.5, -40, 1), "<i2").astype(np.int32) + np.frombuffer(tone(0.5), "<i2")
    ).clip(-32767, 32767)
    assert VadEvent.START in vad.push(mixed.astype("<i2").tobytes())


def test_vad_handles_odd_chunk_sizes() -> None:
    vad = EnergyVad(RATE, start_ms=100, end_ms=200)
    data = bytes(8000) + tone(0.4) + bytes(16000)
    events = []
    for i in range(0, len(data), 333):  # odd sizes, including half samples
        events += vad.push(data[i : i + 333])
    assert events == [VadEvent.START, VadEvent.END]


# --- corpus ---------------------------------------------------------------------------------------------------


def test_corpus_build_writes_manifest_and_attribution(corpus_dir: Path) -> None:
    manifest = json.loads((corpus_dir / MANIFEST).read_text())
    roles = {c["role"] for c in manifest["clips"]}
    assert roles == {"aut", "persona"}
    persona = next(c for c in manifest["clips"] if c["role"] == "persona")
    assert {"pcm8000", "pcm16000", "pcm24000", "pcm48000", "mp3"} <= persona["files"].keys()
    assert (corpus_dir / "ATTRIBUTION.txt").exists()
    mp3 = (corpus_dir / persona["files"]["mp3"]).read_bytes()
    assert mp3[0] == 0xFF and (mp3[1] & 0xE0) == 0xE0  # MPEG frame sync
    pcm = (corpus_dir / persona["files"]["pcm16000"]).read_bytes()
    assert len(pcm) / 32000 == pytest.approx(persona["durationS"], abs=0.01)
    assert -24 < rms_dbfs(pcm) < -16  # normalised to about -20 dBFS


def test_corpus_loads_only_requested_formats(corpus_dir: Path, aut_corpus: Corpus) -> None:
    clip = aut_corpus.clips(Role.AUT)[0]
    assert len(aut_corpus.audio(clip, pcm_key(48000))) == pytest.approx(
        len(aut_corpus.audio(clip, pcm_key(16000))) * 3, rel=0.01
    )
    with pytest.raises(CorpusError):
        aut_corpus.audio(clip, "mp3")
    with pytest.raises(CorpusError):
        Corpus.load(corpus_dir / "missing", {Role.AUT: []})


def test_corpus_lookup_by_text_and_duration(provider_corpus: Corpus) -> None:
    clip = provider_corpus.clips(Role.PERSONA)[3]
    assert provider_corpus.by_text(Role.PERSONA, "  " + clip.text.upper() + "!! ") == clip
    near = provider_corpus.nearest_duration(Role.PERSONA, clip.duration_s, key="x")
    assert near == provider_corpus.nearest_duration(Role.PERSONA, clip.duration_s, key="x")  # deterministic
    durations = sorted(c.duration_s for c in provider_corpus.clips(Role.PERSONA))
    assert abs(near.duration_s - clip.duration_s) <= durations[-1] - durations[0]
    assert normalize_text("Hello,  World!") == "hello, world"


def test_corpus_pick_respects_bucket_weights(aut_corpus: Corpus) -> None:
    rng = random.Random(3)
    picks = {aut_corpus.pick(Role.AUT, rng, {"medium": 1.0}).bucket for _ in range(50)}
    assert picks == {Bucket.MEDIUM}
    assert bucket_for(1.0) == Bucket.SHORT and bucket_for(20) == Bucket.MONOLOGUE


def test_trim_and_normalize() -> None:
    audio = np.concatenate(
        [np.zeros(16000, np.float32), np.full(8000, 0.5, np.float32), np.zeros(16000, np.float32)]
    )
    trimmed = cb.trim(audio, 16000)
    assert 8000 <= trimmed.size <= 8000 + 2 * 800 + 160
    assert cb._dbfs(cb.normalize(trimmed[2000:6000])) == pytest.approx(cb.TARGET_DBFS, abs=0.5)


def test_dailytalk_reader(tmp_path: Path) -> None:
    root = tmp_path / "dailytalk"
    (root / "data" / "0").mkdir(parents=True)
    meta = {
        "0": {
            "0": {"speaker": 0, "text": "Hi there."},
            "1": {"speaker": 1, "text": "Hello."},
            "2": {"speaker": 0, "text": ""},
        }
    }
    (root / "metadata.json").write_text(json.dumps(meta))
    for name in ("0_0_d0", "1_1_d0", "2_0_d0"):
        (root / "data" / "0" / f"{name}.wav").write_bytes(wav_bytes(tone(1.0), RATE))
    refs = cb.dailytalk(tmp_path)
    assert [(r.speaker, r.text) for r in refs] == [("0", "Hi there."), ("1", "Hello.")]
    audio, rate = refs[0].load()
    assert rate == RATE and audio.size == RATE


# --- pacer ----------------------------------------------------------------------------------------------------


class VirtualTime:
    def __init__(self) -> None:
        self.now = 100.0

    def clock(self) -> float:
        return self.now

    async def sleep(self, s: float) -> None:
        self.now += s
        await asyncio.sleep(0)


async def test_downlink_paces_on_an_absolute_schedule() -> None:
    vt = VirtualTime()
    sent: list[tuple[float, int]] = []

    async def send(b: bytes) -> None:
        sent.append((vt.now, len(b)))

    dl = Downlink(send, sample_rate=RATE, frame_ms=20, lead_ms=100, clock=vt.clock, sleep=vt.sleep)
    task = asyncio.create_task(dl.run())
    result = await dl.say(bytes(RATE * 2))  # 1 s
    task.cancel()
    assert result.completed and result.total_s == pytest.approx(1.0)
    assert len(sent) == 50 and all(n == 640 for _, n in sent)
    start = sent[0][0]
    # Frame i goes out at t0 + i*20ms - 100ms lead: the first 6 immediately, then one per 20 ms.
    assert sent[10][0] - start == pytest.approx(0.1)
    assert result.ended_at - start == pytest.approx(1.0)


async def test_downlink_cut_reports_what_was_played() -> None:
    vt = VirtualTime()

    async def send(_: bytes) -> None:
        if vt.now > 100.5:
            dl.cut()

    dl = Downlink(send, sample_rate=RATE, frame_ms=20, lead_ms=0, clock=vt.clock, sleep=vt.sleep)
    task = asyncio.create_task(dl.run())
    result = await dl.say(bytes(RATE * 4))
    task.cancel()
    assert not result.completed
    assert result.played_s == pytest.approx(0.52, abs=0.03)
    assert not dl.speaking


async def test_downlink_real_time_drift_is_small() -> None:
    sent = 0

    async def send(b: bytes) -> None:
        nonlocal sent
        sent += len(b)

    dl = Downlink(send, sample_rate=RATE, frame_ms=20, lead_ms=0)
    task = asyncio.create_task(dl.run())
    t0 = time.monotonic()
    await dl.say(bytes(int(RATE * 2 * 1.5)))
    elapsed = time.monotonic() - t0
    task.cancel()
    assert sent == int(RATE * 2 * 1.5)
    assert elapsed == pytest.approx(1.5 - 0.02, abs=0.03)  # the last frame is sent at its due time
