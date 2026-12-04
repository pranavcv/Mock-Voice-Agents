"""The mock custom agent: what nva's custom websocket transport dials.

    loadlab agent --profiles profiles/agent.yaml --port 8765 --models-url http://localhost:8766/openai/v1

Any path upgrades to a websocket. With `LOADLAB_AGENT_TOKEN` set, the handshake must carry
`Authorization: Bearer <token>` (nva sends the agent's configured auth token that way); it is compared, never logged.
"""

from __future__ import annotations

import hmac
import logging
import os
import uuid
from pathlib import Path

from aiohttp import web

from loadlab.agent.call import AgentCall, CallRecord
from loadlab.agent.pipeline import Models
from loadlab.agent.profiles import ProfileBook, ProfileError
from loadlab.runtime import new_loop

log = logging.getLogger("loadlab.agent")

PROFILES = web.AppKey("profiles", ProfileBook)
MODELS = web.AppKey("models", Models)
TOKEN = web.AppKey("token", str)


def _authorized(request: web.Request, token: str) -> bool:
    if not token:
        return True
    scheme, _, value = request.headers.get("Authorization", "").partition(" ")
    return scheme.lower() == "bearer" and hmac.compare_digest(value.encode(), token.encode())


async def healthz(_: web.Request) -> web.Response:
    return web.json_response({"ok": True})


async def handle(request: web.Request) -> web.StreamResponse:
    app = request.app
    if not _authorized(request, app[TOKEN]):
        return web.Response(status=401, text="unauthorized")
    try:
        profile = app[PROFILES].resolve(request.query)
    except ProfileError as exc:
        log.warning("rejecting handshake: %s", exc)
        return web.Response(status=400, text=str(exc))
    ws = web.WebSocketResponse(max_msg_size=4 * 1024 * 1024, autoping=True)
    await ws.prepare(request)
    record = CallRecord(session_id=f"loadlab-{uuid.uuid4().hex[:16]}", profile=profile.name)
    try:
        await AgentCall(ws, profile, app[MODELS], record).run()
    finally:
        log.info(
            "call %s ended=%s agent_turns=%d caller_turns=%d interruptions=%d error=%s",
            record.session_id,
            record.end,
            record.agent_turns,
            record.caller_turns,
            record.interruptions,
            record.error,
        )
    return ws


def build_app(profiles: ProfileBook, models: Models, token: str) -> web.Application:
    app = web.Application()
    app[PROFILES] = profiles
    app[MODELS] = models
    app[TOKEN] = token

    async def _close(app: web.Application) -> None:
        await app[MODELS].close()

    app.on_cleanup.append(_close)
    app.router.add_get("/healthz", healthz)
    app.router.add_get("/{tail:.*}", handle)
    return app


def serve(profiles_path: Path | None, host: str, port: int, models_url: str) -> None:
    profiles = ProfileBook.from_yaml(profiles_path) if profiles_path else ProfileBook({})
    log.info(
        "mock agent on %s:%d, models at %s, profiles %s", host, port, models_url, sorted(profiles.profiles)
    )
    app = build_app(profiles, Models(models_url), os.environ.get("LOADLAB_AGENT_TOKEN", ""))
    web.run_app(app, host=host, port=port, print=None, access_log=None, loop=new_loop())
