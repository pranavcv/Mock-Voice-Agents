"""Receives what a call leaves behind when the driver plays the backend.

- `POST /voice-simulation/callback/end-of-call`: nva's end-of-call report (point nva's `NETRA_BACKEND_URL` here for
  driver runs). The Bearer token is checked against the run's `callbackToken`, as the backend would.
- `POST /livekit/webhook`: LiveKit webhooks (add this URL next to the backend's in livekit-server's `webhook.urls`).
  Verified with the LiveKit key/secret. Gives join times per identity and the bridge's final attributes
  (`bridge.end_cause`, ...) from `participant_left`.

Both are appended to JSONL files and handed to the driver through callbacks.
"""

from __future__ import annotations

import hmac
import json
import logging
import time
from collections.abc import Callable
from pathlib import Path
from typing import IO, Any

from aiohttp import web
from google.protobuf.json_format import MessageToDict
from livekit import api

log = logging.getLogger("loadlab.sink")

REPORT_PATH = "/voice-simulation/callback/end-of-call"
WEBHOOK_PATH = "/livekit/webhook"

ReportCallback = Callable[[str, dict[str, Any], bool], None]
WebhookCallback = Callable[[dict[str, Any]], None]


class Sink:
    def __init__(
        self,
        out_dir: Path,
        *,
        tokens: dict[str, str] | None = None,
        lk_key: str | None = None,
        lk_secret: str | None = None,
        on_report: ReportCallback | None = None,
        on_webhook: WebhookCallback | None = None,
    ) -> None:
        out_dir.mkdir(parents=True, exist_ok=True)
        self.tokens = tokens if tokens is not None else {}
        self._reports: IO[str] = (out_dir / "reports.jsonl").open("a", encoding="utf-8")
        self._webhooks: IO[str] = (out_dir / "webhooks.jsonl").open("a", encoding="utf-8")
        self._receiver = (
            api.WebhookReceiver(api.TokenVerifier(lk_key, lk_secret)) if lk_key and lk_secret else None
        )
        self._on_report = on_report
        self._on_webhook = on_webhook
        self.reports = 0
        self.webhooks = 0

    def close(self) -> None:
        self._reports.close()
        self._webhooks.close()

    def _write(self, f: IO[str], entry: dict[str, Any]) -> None:
        f.write(json.dumps(entry, separators=(",", ":"), default=str) + "\n")
        f.flush()

    async def report(self, request: web.Request) -> web.Response:
        try:
            body = await request.json()
        except ValueError:
            return web.json_response({"error": "body is not JSON"}, status=400)
        call = body.get("call") if isinstance(body, dict) else None
        run_id = str(call.get("id")) if isinstance(call, dict) and call.get("id") else ""
        if not run_id:
            return web.json_response({"error": "call.id is missing"}, status=400)
        header = request.headers.get("Authorization", "")
        expected = self.tokens.get(run_id)
        auth_ok = expected is not None and hmac.compare_digest(header.encode(), f"Bearer {expected}".encode())
        self._write(
            self._reports, {"receivedAt": time.time(), "runId": run_id, "authOk": auth_ok, "body": body}
        )
        self.reports += 1
        if self._on_report is not None:
            self._on_report(run_id, body, auth_ok)
        # Accept even with a bad token: a 4xx is final for nva and the report would be lost; authOk records it.
        return web.json_response({"ok": True})

    async def webhook(self, request: web.Request) -> web.Response:
        body = await request.text()
        if self._receiver is None:
            return web.json_response({"error": "webhook verification is not configured"}, status=503)
        try:
            event = self._receiver.receive(body, request.headers.get("Authorization", ""))
        except Exception:  # noqa: BLE001 - any verification failure is a 401; never log the token
            return web.json_response({"error": "invalid webhook signature"}, status=401)
        entry = {"receivedAt": time.time(), **MessageToDict(event, preserving_proto_field_name=True)}
        self._write(self._webhooks, entry)
        self.webhooks += 1
        if self._on_webhook is not None:
            self._on_webhook(entry)
        return web.json_response({"ok": True})


SINK = web.AppKey("sink", Sink)


def build_app(sink: Sink) -> web.Application:
    app = web.Application(client_max_size=8 * 1024 * 1024)
    app[SINK] = sink
    app.router.add_post(REPORT_PATH, sink.report)
    app.router.add_post(WEBHOOK_PATH, sink.webhook)

    async def health(_: web.Request) -> web.Response:
        return web.json_response({"ok": True, "reports": sink.reports, "webhooks": sink.webhooks})

    app.router.add_get("/healthz", health)
    return app
