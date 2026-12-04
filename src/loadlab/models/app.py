"""The mock models service: every vendor on one port, each under its own path prefix.

    loadlab models --corpus corpus-data --profiles profiles/models.yaml --port 8766

| Vendor   | Base URL to configure                     |
|----------|-------------------------------------------|
| OpenAI   | `<host>/openai/v1` (also `<host>/v1`)     |
| Deepgram | `<host>/deepgram/v1/listen`, `.../speak`  |
| Cartesia | `<host>/cartesia`                         |
| Smallest | `<host>/smallest/waves/v1`                |

`LOADLAB_VENDORS` (comma-separated, default all) turns vendors off. Any API key is accepted and never checked.
"""

from __future__ import annotations

import logging
import os
from pathlib import Path

from aiohttp import web

from loadlab.corpus import MP3_KEY, MP3_RATE, Corpus, Role, pcm_key
from loadlab.models import cartesia, deepgram, openai_api, smallest
from loadlab.models.engine import Engine
from loadlab.models.openai_api import ENGINE, error
from loadlab.models.profiles import ProfileBook
from loadlab.runtime import new_loop

log = logging.getLogger("loadlab.models")

VENDORS = {
    "openai": lambda app: (openai_api.add_routes(app, "/openai/v1"), openai_api.add_routes(app, "/v1")),
    "deepgram": lambda app: deepgram.add_routes(app, "/deepgram"),
    "cartesia": lambda app: cartesia.add_routes(app, "/cartesia"),
    "smallest": lambda app: smallest.add_routes(app, "/smallest/waves/v1"),
}


async def healthz(_: web.Request) -> web.Response:
    return web.json_response({"ok": True})


async def unknown_route(request: web.Request) -> web.Response:
    """Log anything a client calls that is not mocked, so a missing endpoint is obvious."""
    log.warning("no mock for %s %s", request.method, request.path)
    return error(404, f"loadlab does not mock {request.method} {request.path}")


def build_app(engine: Engine, vendors: list[str] | None = None) -> web.Application:
    # STT uploads are a few seconds of 16-bit audio; 25 MB is OpenAI's own limit.
    app = web.Application(client_max_size=25 * 1024 * 1024)
    app[ENGINE] = engine
    app.router.add_get("/healthz", healthz)
    for name in vendors or list(VENDORS):
        if name not in VENDORS:
            raise ValueError(f"unknown vendor {name!r}; known: {sorted(VENDORS)}")
        VENDORS[name](app)
    app.router.add_route("*", "/{tail:.*}", unknown_route)
    return app


def load_corpus(root: Path) -> Corpus:
    # 24 kHz is what every TTS here sends by default; other rates are resampled from it once and cached.
    return Corpus.load(root, {Role.PERSONA: [MP3_KEY, pcm_key(MP3_RATE)], Role.AUT: [pcm_key(MP3_RATE)]})


def serve(corpus_dir: Path, profiles_path: Path | None, host: str, port: int) -> None:
    book = ProfileBook.from_yaml(profiles_path) if profiles_path else ProfileBook({})
    vendors = [
        v.strip() for v in os.environ.get("LOADLAB_VENDORS", ",".join(VENDORS)).split(",") if v.strip()
    ]
    corpus = load_corpus(corpus_dir)
    log.info("mock models on %s:%d, vendors %s", host, port, vendors)
    app = build_app(Engine(corpus, book), vendors)
    web.run_app(app, host=host, port=port, print=None, access_log=None, loop=new_loop())
