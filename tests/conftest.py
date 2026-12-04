from __future__ import annotations

from pathlib import Path

import pytest

from loadlab import corpus_build as cb
from loadlab.corpus import Corpus, Role, pcm_key
from loadlab.dist import constant
from loadlab.models.app import load_corpus
from loadlab.models.engine import Engine
from loadlab.models.profiles import ModelProfile, ProfileBook

RATES = (8000, 16000, 24000, 48000)

#: Answers as fast as possible, so tests do not wait on simulated latency.
QUICK = ModelProfile(
    name="quick",
    llm_ttft=constant(1),
    llm_tokens_per_s=(5000.0, 5000.0),
    tts_ttfb=constant(1),
    tts_speed_x=100.0,
    stt_base=constant(1),
    stt_per_audio_s_ms=0.0,
    stt_endpoint_ms=300,
)


@pytest.fixture(scope="session")
def corpus_dir(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """A small synthetic corpus, built once per test session through the real builder."""
    out = tmp_path_factory.mktemp("corpus")
    cb.build(cb.synthetic(per_speaker=24), out, source="synthetic", max_per_role=24, monologue_share=0.1)
    return out


@pytest.fixture(scope="session")
def aut_corpus(corpus_dir: Path) -> Corpus:
    return Corpus.load(corpus_dir, {Role.AUT: [pcm_key(r) for r in RATES], Role.PERSONA: [pcm_key(16000)]})


@pytest.fixture(scope="session")
def models_corpus(corpus_dir: Path) -> Corpus:
    return load_corpus(corpus_dir)


@pytest.fixture
def engine(models_corpus: Corpus) -> Engine:
    """A fresh engine per test: what was spoken in one test must not be heard in another."""
    book = ProfileBook(
        {
            "quick": QUICK,
            "ender": QUICK.model_copy(update={"name": "ender", "end_call_after_turns": 2, "end_call_p": 1.0}),
        },
        {
            name: "quick"
            for name in (
                "gpt-4o-mini",
                "whisper-1",
                "gpt-4o-mini-tts",
                "tts-1",
                "loadlab-agent",
                "nova-3",
                "aura-2-hyperion-en",
                "ink-whisper",
                "sonic-2",
                "pulse",
                "lightning_v3.1_pro",
            )
        },
    )
    return Engine(models_corpus, book)
