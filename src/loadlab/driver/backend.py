"""Play the backend's part of starting one call.

Three services (`dispatch_call`), as the backend does (docs/architecture.md in netra-voice-subsystems, "Call
lifecycle" and "Contracts"):
- Redis `run:{id}:nva`: `{stt|llm|tts: {apiKey: <enc>}, callbackToken}`; `run:{id}:bridge`: `{testRunItemId, callSetup}`.
- Room `test-run-{id}` with metadata `{org_id, project_id, session_id, nva: {...}}`, empty/departure timeouts.
- Dispatch `netra-voice-agent`, `netra-bridge` (job metadata `{testRunItemId}`) and `netra-recorder`.
The agent names are wire names: they must match the workers' (`netra-recorder`, not the old `netra-egress`).

Single service (`dispatch_single`), as the backend did up to `6622ffc2` (`worker-dispatch.contract.ts`): one
`POST {worker}/simulations` with the whole call, credentials encrypted inline, `Bearer COMMON_ENCRYPTION_KEY`. The
worker reports to `callback.url` and streams the call's audio to `{callback.url}/audio`, both with the callback token.
"""

from __future__ import annotations

import copy
import json
import secrets
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

import aiohttp
import redis.asyncio
from livekit import api

from loadlab.crypto import encrypt

ROOM_PREFIX = "test-run-"
#: Where the single service reports a run: `{base}{SINGLE_CALLBACK_PATH}{run_id}`, audio at `.../audio`.
SINGLE_CALLBACK_PATH = "/single/callback/"
AGENTS = ("netra-voice-agent", "netra-bridge", "netra-recorder")
REDIS_TTL_S = 3 * 3600
DUMMY_PROVIDER_KEY = "sk-loadlab-not-a-real-key"


def default_nva(provider_url: str) -> dict[str, Any]:
    """A neutral scenario. The pipeline is the OpenAI adapters pointed at the fake providers; models chosen to
    exercise the same client paths as production OpenAI (batch whisper STT, streaming chat, SSE TTS)."""
    return {
        "scenario": {
            "text": "You are calling a support line about a recent order that has not arrived.",
            "goal": "Find out when the order will arrive.",
        },
        "persona": {"name": "Sam", "description": "A polite customer who answers questions briefly."},
        "limits": {
            "maxTurns": 20,
            "maxDurationSeconds": 180,
            "silenceTimeoutMs": 20000,
            "firstSpeaker": "auto",
        },
        "pipeline": {
            "stt": {"provider": "openai", "model": "whisper-1", "baseUrl": provider_url},
            "llm": {"provider": "openai", "model": "gpt-4o-mini", "baseUrl": provider_url},
            "tts": {
                "provider": "openai",
                "model": "gpt-4o-mini-tts",
                "voice": "alloy",
                "baseUrl": provider_url,
            },
        },
    }


@dataclass
class CallSpec:
    aut_url: str
    nva: dict[str, Any]
    aut_token: str | None = None
    org_id: str = "org-loadlab"
    project_id: str = "proj-loadlab"
    empty_timeout_s: int = 120
    departure_timeout_s: int = 10
    extra_metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class Dispatched:
    run_id: str
    room: str
    callback_token: str


def new_run_id() -> str:
    return "lt" + secrets.token_hex(6)


def with_overrides(
    nva: dict[str, Any], *, max_duration_s: int | None, max_turns: int | None
) -> dict[str, Any]:
    out = copy.deepcopy(nva)
    limits = out.setdefault("limits", {})
    if max_duration_s is not None:
        limits["maxDurationSeconds"] = max_duration_s
    if max_turns is not None:
        limits["maxTurns"] = max_turns
    return out


async def dispatch_call(
    lk: api.LiveKitAPI, rds: redis.asyncio.Redis, spec: CallSpec, encryption_key: str, run_id: str
) -> Dispatched:
    room = f"{ROOM_PREFIX}{run_id}"
    callback_token = secrets.token_urlsafe(24)
    call_setup: dict[str, Any] = {"platform": "websocket", "url": spec.aut_url}
    if spec.aut_token:
        call_setup["encryptedAuthToken"] = encrypt(spec.aut_token, encryption_key)
    nva_secrets: dict[str, Any] = {
        stage: {"apiKey": encrypt(DUMMY_PROVIDER_KEY, encryption_key)} for stage in ("stt", "llm", "tts")
    }
    nva_secrets["callbackToken"] = callback_token
    await rds.set(
        f"run:{run_id}:bridge", json.dumps({"testRunItemId": run_id, "callSetup": call_setup}), ex=REDIS_TTL_S
    )
    await rds.set(f"run:{run_id}:nva", json.dumps(nva_secrets), ex=REDIS_TTL_S)

    metadata = {
        "org_id": spec.org_id,
        "project_id": spec.project_id,
        "session_id": run_id,
        "nva": spec.nva,
        **spec.extra_metadata,
    }
    await lk.room.create_room(
        api.CreateRoomRequest(
            name=room,
            metadata=json.dumps(metadata),
            empty_timeout=spec.empty_timeout_s,
            departure_timeout=spec.departure_timeout_s,
        )
    )
    for agent in AGENTS:
        job_md = json.dumps({"testRunItemId": run_id}) if agent == "netra-bridge" else ""
        await lk.agent_dispatch.create_dispatch(
            api.CreateAgentDispatchRequest(agent_name=agent, room=room, metadata=job_md)
        )
    return Dispatched(run_id, room, callback_token)


class Rejected(Exception):
    """The single service refused the dispatch (503 at capacity or draining, or any other non-2xx)."""

    def __init__(self, status: int, retry_after: str | None) -> None:
        super().__init__(f"HTTP {status}")
        self.status = status
        self.retry_after = retry_after


def single_payload(
    spec: CallSpec, encryption_key: str, run_id: str, callback_url: str, callback_token: str
) -> dict[str, Any]:
    """The same call as `dispatch_call`'s, in the single service's dispatch shape."""
    call_setup: dict[str, Any] = {"platform": "websocket", "url": spec.aut_url}
    if spec.aut_token:
        call_setup["encryptedAuthToken"] = encrypt(spec.aut_token, encryption_key)
    pipeline = {
        stage: {**cfg, "encryptedApiKey": encrypt(DUMMY_PROVIDER_KEY, encryption_key)}
        for stage, cfg in spec.nva["pipeline"].items()
    }
    payload: dict[str, Any] = {
        "testRunItemId": run_id,
        "callSetup": call_setup,
        "scenario": spec.nva.get("scenario") or {},
        "persona": spec.nva.get("persona") or {},
        "limits": spec.nva.get("limits") or {},
        "pipeline": pipeline,
        "callback": {"url": callback_url, "token": callback_token},
    }
    if spec.nva.get("backgroundNoise"):
        payload["backgroundNoise"] = spec.nva["backgroundNoise"]
    return payload


async def dispatch_single(
    http: aiohttp.ClientSession,
    worker_url: str,
    spec: CallSpec,
    encryption_key: str,
    run_id: str,
    callback_base: str,
    on_token: Callable[[str], None] | None = None,
) -> Dispatched:
    callback_token = secrets.token_urlsafe(24)
    if on_token is not None:
        on_token(callback_token)
    callback_url = f"{callback_base.rstrip('/')}{SINGLE_CALLBACK_PATH}{run_id}"
    body = single_payload(spec, encryption_key, run_id, callback_url, callback_token)
    async with http.post(
        f"{worker_url.rstrip('/')}/simulations",
        json=body,
        headers={"Authorization": f"Bearer {encryption_key}"},
        timeout=aiohttp.ClientTimeout(total=30),
    ) as resp:
        if resp.status >= 300:
            raise Rejected(resp.status, resp.headers.get("Retry-After"))
    return Dispatched(run_id, "", callback_token)
