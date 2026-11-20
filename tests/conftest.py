from __future__ import annotations

from pathlib import Path

import pytest

from loadlab import corpus_build as cb
from loadlab.corpus import MP3_KEY, Corpus, Role, pcm_key

RATES = (8000, 16000, 24000, 48000)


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
def provider_corpus(corpus_dir: Path) -> Corpus:
    return Corpus.load(corpus_dir, {Role.PERSONA: [MP3_KEY, pcm_key(24000)], Role.AUT: []})
