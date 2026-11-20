"""Everything the mock AUT can send must be valid under the bridge's own standard-event models.

These import the bridge (a dev-only path dependency), so a change to the bridge's websocket contract fails here instead
of quietly turning mock events into `provider.raw` during a load test.
"""

from __future__ import annotations

import random

import pytest
from bridge.config.crypto import decrypt
from bridge.config.models import BridgeConfig
from bridge.connectors.base import AutEvent
from bridge.events.standard import PROVIDER_RAW, STANDARD_PAYLOADS
from bridge.events.websocket import WebsocketMapper

from loadlab.aut import events as ev
from loadlab.crypto import encrypt

KEY = "957f683996fb6344f724c6ed113794bb5aae8e7d41bf1f759068940229b74dd0"  # dev-only key from the bridge docs


def every_event() -> list[dict]:
    name, args, result = ev.pick_tool(random.Random(0))
    return [
        ev.call_started("loadlab-1", 24000),
        ev.call_ended("aut_ended", "done"),
        ev.call_ended("user_ended", "hangup"),
        ev.agent_state("thinking"),
        ev.agent_state("speaking"),
        ev.agent_state("listening"),
        ev.user_state("speaking"),
        ev.user_state("listening"),
        ev.speech(True, "bot", 1),
        ev.speech(False, "bot", 1),
        ev.speech_interrupted("s-b1"),
        ev.transcript_final("bot", "Hello there.", "s-b1"),
        ev.transcript_final("user", "Hi.", "s-u1"),
        ev.transcript_final("bot", "Hello", "s-b2", interrupted=True),
        ev.transcript_partial("bot", "Hello", "s-b1"),
        ev.llm_output("Hello ", "s-b1"),
        ev.tts_input("Hello there."),
        ev.tts_progress("Hello", 1),
        ev.tool_call("c1", name, args),
        ev.tool_progress("c1", name, "started"),
        ev.tool_progress("c1", name, "done"),
        ev.tool_result("c1", name, result),
        ev.turn_metrics("s-b1", think_ms=700, started_at=1, stopped_at=2),
        ev.usage(5, 300),
    ]


@pytest.mark.parametrize("event", every_event(), ids=lambda e: e["type"])
def test_event_is_valid_standard_payload_without_unknown_fields(event: dict) -> None:
    model = STANDARD_PAYLOADS[event["type"]]
    payload = model.model_validate({k: v for k, v in event.items() if k != "type"})
    # The models keep extra fields, so a typo would pass validation; catch it here.
    assert not payload.model_extra, f"fields the bridge does not know: {sorted(payload.model_extra or {})}"


def test_bridge_mapper_never_degrades_mock_events_to_provider_raw() -> None:
    mapper = WebsocketMapper()
    for event in every_event():
        mapped = mapper.map(AutEvent(event["type"], event))
        assert [m.type for m in mapped] == [event["type"]]
        assert all(m.type != PROVIDER_RAW for m in mapped)


def test_enum_values_are_known_to_the_bridge() -> None:
    mapper = WebsocketMapper()
    for event in (ev.call_ended("aut_ended", "x"), ev.agent_state("thinking"), ev.user_state("speaking")):
        data = mapper.map(AutEvent(event["type"], event))[0].data
        assert "unknown" not in data.values()


def test_driver_encryption_round_trips_through_the_bridge() -> None:
    assert decrypt(encrypt("sk-loadlab", KEY), KEY) == "sk-loadlab"


def test_driver_bridge_config_is_accepted_by_the_bridge() -> None:
    raw = {
        "testRunItemId": "lt1",
        "callSetup": {
            "platform": "websocket",
            "url": "ws://x/ws?profile=a",
            "encryptedAuthToken": encrypt("t", KEY),
        },
    }
    config = BridgeConfig.model_validate(raw, context={"encryption_key": KEY})
    assert config.test_run_item_id == "lt1"
