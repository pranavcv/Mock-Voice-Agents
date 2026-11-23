# simulation-mock-services: everything a voice simulation needs that would otherwise be paid for, in one container.
#
#   :8765  mock agent under test   ws://<host>:8765/ws?profile=realistic   (custom websocket, the standard vocabulary)
#   :8766  mock models             http://<host>:8766/v1                   (OpenAI-compatible STT, LLM and TTS)
#
# Both ports also answer GET /healthz and GET /metrics. The speech corpus is built into the image (Mini LibriSpeech,
# CC BY 4.0), so `docker run` is all it takes. Build from the repository root:
#
#   docker build -f docker/simulation-mocks/Dockerfile -t simulation-mock-services .
#   docker run -d --name simulation-mocks -p 8765:8765 -p 8766:8766 simulation-mock-services
#
# Same pinned base and uv as the rest of the repo (and netra-voice-subsystems).
ARG PYTHON_IMAGE=python:3.13-slim-bookworm@sha256:a5a7017efc5969e00ae2b91c8eb0631049a569652aa4ffc4501769049ae45c72

# ---- dependencies only: changes only when pyproject.toml / uv.lock do ----------------------------------------------
FROM ${PYTHON_IMAGE} AS deps
COPY --from=ghcr.io/astral-sh/uv:0.12.2@sha256:069a51314a7bb6031777a9273205fe1b0b19e914ef418207d1338b268df641dd /uv /usr/local/bin/uv
ENV PYTHONUNBUFFERED=1 UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy PATH="/app/.venv/bin:$PATH"
WORKDIR /app
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project

# ---- the speech corpus: downloaded and pre-rendered at build time, so nothing is decoded at call time ------------
# Depends only on the corpus code, not the rest of src/, so a code change does not redo this (it takes ~20 minutes).
FROM deps AS corpus
# ffmpeg decodes LibriSpeech's FLAC; only this stage needs it.
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg curl ca-certificates \
    && rm -rf /var/lib/apt/lists/*
ARG LIBRISPEECH_URL=https://www.openslr.org/resources/31/dev-clean-2.tar.gz
ARG MAX_PER_ROLE=300
RUN mkdir -p /raw && curl -fsSL "$LIBRISPEECH_URL" | tar xz -C /raw
COPY src/loadlab/__init__.py src/loadlab/corpus.py src/loadlab/corpus_build.py ./src/loadlab/
RUN PYTHONPATH=src python -c "import json, pathlib; from loadlab import corpus_build as cb; \
print(json.dumps(cb.build(cb.librispeech(pathlib.Path('/raw/LibriSpeech')), pathlib.Path('/corpus'), \
source='librispeech', aut_speakers=None, max_per_role=$MAX_PER_ROLE, seed=1)))" \
    && rm -rf /raw

# ---- the app --------------------------------------------------------------------------------------------------------
FROM deps AS app
COPY README.md ./
COPY src ./src
COPY profiles ./profiles
RUN uv sync --frozen --no-dev

# ---- runtime ------------------------------------------------------------------------------------------------------
FROM ${PYTHON_IMAGE}
# tini is PID 1: it forwards signals to both servers and reaps them.
RUN apt-get update && apt-get install -y --no-install-recommends tini && rm -rf /var/lib/apt/lists/* \
    && useradd --create-home --uid 10001 loadlab && mkdir -p /data && chown loadlab /data
ENV PYTHONUNBUFFERED=1 PATH="/app/.venv/bin:$PATH" AUT_PORT=8765 MODELS_PORT=8766
WORKDIR /app
COPY --from=app /app /app
COPY --from=corpus /corpus /corpus
COPY docker/simulation-mocks/entrypoint.sh /usr/local/bin/simulation-mocks
USER loadlab

EXPOSE 8765 8766
HEALTHCHECK --interval=15s --timeout=3s --start-period=30s --retries=3 \
    CMD ["python", "-c", "import os, urllib.request as u; [u.urlopen(f'http://127.0.0.1:{os.environ[p]}/healthz', timeout=2) for p in ('AUT_PORT', 'MODELS_PORT')]"]

ENTRYPOINT ["/usr/bin/tini", "-g", "--", "simulation-mocks"]
