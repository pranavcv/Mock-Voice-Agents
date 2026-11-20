# Same pinned base and uv as netra-voice-subsystems' images (Dependabot bumps both there; keep in step).
FROM python:3.13-slim-bookworm@sha256:a5a7017efc5969e00ae2b91c8eb0631049a569652aa4ffc4501769049ae45c72

COPY --from=ghcr.io/astral-sh/uv:0.12.2@sha256:069a51314a7bb6031777a9273205fe1b0b19e914ef418207d1338b268df641dd /uv /usr/local/bin/uv

# ffmpeg only for `loadlab verify` (decodes sampled recordings to check both channels are audible).
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg && rm -rf /var/lib/apt/lists/*

RUN useradd --create-home --uid 10001 loadlab && mkdir /app && chown loadlab /app
USER loadlab
WORKDIR /app
ENV PYTHONUNBUFFERED=1 UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy PATH="/app/.venv/bin:$PATH"

COPY --chown=loadlab pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project

COPY --chown=loadlab README.md ./
COPY --chown=loadlab src ./src
COPY --chown=loadlab profiles ./profiles
RUN uv sync --frozen --no-dev

# The corpus is mounted at /corpus (built with `loadlab corpus build`, never baked into the image).
HEALTHCHECK --interval=15s --timeout=3s --start-period=20s --retries=3 \
    CMD ["python", "-c", "import os, urllib.request; urllib.request.urlopen(f'http://127.0.0.1:{os.environ.get(\"PORT\", \"8765\")}/healthz', timeout=2)"]

ENTRYPOINT ["loadlab"]
CMD ["--help"]
