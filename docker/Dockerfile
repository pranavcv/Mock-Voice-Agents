# The loadlab image: the mock models (`loadlab models`) and the mock custom agent (`loadlab agent`); compose runs
# one container of each from it. The speech corpus (Mini LibriSpeech, CC BY 4.0) is built into the image.
#
#   docker build -f docker/Dockerfile -t loadlab .
ARG PYTHON_IMAGE=python:3.13-slim-bookworm@sha256:a5a7017efc5969e00ae2b91c8eb0631049a569652aa4ffc4501769049ae45c72

# ---- dependencies only: changes only when pyproject.toml / uv.lock do ----------------------------------------------
FROM ${PYTHON_IMAGE} AS deps
COPY --from=ghcr.io/astral-sh/uv:0.12.2@sha256:069a51314a7bb6031777a9273205fe1b0b19e914ef418207d1338b268df641dd /uv /usr/local/bin/uv
ENV PYTHONUNBUFFERED=1 UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy PATH="/app/.venv/bin:$PATH"
WORKDIR /app
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project

# ---- the speech corpus: downloaded and pre-rendered once (~20 minutes), cached until the corpus code changes ------
FROM deps AS corpus
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg curl ca-certificates \
    && rm -rf /var/lib/apt/lists/*
ARG LIBRISPEECH_URL=https://www.openslr.org/resources/31/dev-clean-2.tar.gz
ARG MAX_PER_ROLE=300
RUN mkdir -p /raw && curl -fsSL "$LIBRISPEECH_URL" | tar xz -C /raw
COPY src/loadlab/__init__.py src/loadlab/corpus.py src/loadlab/corpus_build.py ./src/loadlab/
RUN PYTHONPATH=src python -c "import json, pathlib; from loadlab import corpus_build as cb; \
print(json.dumps(cb.build(cb.librispeech(pathlib.Path('/raw/LibriSpeech')), pathlib.Path('/corpus'), \
source='librispeech', max_per_role=$MAX_PER_ROLE, seed=1)))" \
    && rm -rf /raw

# ---- the app --------------------------------------------------------------------------------------------------------
FROM deps AS app
COPY README.md ./
COPY src ./src
COPY profiles ./profiles
RUN uv sync --frozen --no-dev

# ---- runtime ------------------------------------------------------------------------------------------------------
FROM ${PYTHON_IMAGE}
RUN apt-get update && apt-get install -y --no-install-recommends tini && rm -rf /var/lib/apt/lists/* \
    && useradd --create-home --uid 10001 loadlab
ENV PYTHONUNBUFFERED=1 PATH="/app/.venv/bin:$PATH" CORPUS_DIR=/corpus
WORKDIR /app
COPY --from=app /app /app
COPY --from=corpus /corpus /corpus
USER loadlab
ENTRYPOINT ["/usr/bin/tini", "--", "loadlab"]
CMD ["models"]
