"""How the mock agent behaves on a call: a named profile from `profiles/agent.yaml`, plus query overrides.

nva dials the agent URL verbatim, query string included, so one deployment can play several agents:

    wss://<host>/<secret>/ws?profile=telephony&greet=false

A bad value fails the handshake with 400, which nva reports as a failed connect (loud, as a typo should be).
"""

from __future__ import annotations

from collections.abc import Mapping
from enum import StrEnum
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError

RATES = (8000, 16000, 24000, 48000)


class EventLevel(StrEnum):
    """What the agent tells nva besides audio."""

    NONE = "none"  # call.started and call.ended only: nva falls back to its own transcript of the agent
    MINIMAL = "minimal"  # + transcript.final for both roles
    REALISTIC = "realistic"  # + agent.state, speech.*, tool.*, turn.metrics, a partial per turn


class Silence(StrEnum):
    NONE = "none"  # send nothing between utterances (most agents)
    FILL = "fill"  # send zeros between utterances, as a telephony line does


class AgentProfile(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str = "default"
    sample_rate: int = 16000
    greet: bool = True  # the agent speaks first
    started: bool = True  # sends call.started; off, nva assumes 16 kHz and starts the call at the first audio
    events: EventLevel = EventLevel.REALISTIC
    silence: Silence = Silence.NONE
    endpoint_ms: int = Field(default=700, ge=100, le=5000)  # quiet that ends the caller's turn
    vad_start_ms: int = Field(default=150, ge=20, le=2000)
    barge_in_ms: int = Field(default=300, ge=20, le=5000)  # caller speech over the agent that stops it
    reprompt_after_s: float = Field(default=8.0, ge=1)
    max_reprompts: int = Field(default=3, ge=0)
    tool_call_p: float = Field(default=0.15, ge=0, le=1)  # a lookup tool the agent "runs" before some replies
    frame_ms: int = Field(default=20, ge=5, le=200)
    lead_ms: int = Field(default=100, ge=0, le=2000)


class ProfileError(ValueError):
    pass


# query parameter -> (profile field, parser)
QUERY_FIELDS: dict[str, tuple[str, Any]] = {
    "sr": ("sample_rate", int),
    "greet": ("greet", lambda s: s.lower() in {"1", "true", "yes"}),
    "started": ("started", lambda s: s.lower() in {"1", "true", "yes"}),
    "events": ("events", EventLevel),
    "silence": ("silence", Silence),
    "tool_p": ("tool_call_p", float),
    "endpoint_ms": ("endpoint_ms", int),
}


class ProfileBook:
    def __init__(self, profiles: Mapping[str, AgentProfile]) -> None:
        self.profiles = {"default": AgentProfile(), **profiles}
        bad = sorted({p.sample_rate for p in self.profiles.values()} - set(RATES))
        if bad:
            raise ProfileError(f"sample rates {bad} are not supported; use one of {RATES}")

    @classmethod
    def from_yaml(cls, path: Path) -> ProfileBook:
        raw = yaml.safe_load(path.read_text()) or {}
        try:
            return cls({name: AgentProfile(name=name, **(body or {})) for name, body in raw.items()})
        except ValidationError as exc:
            raise ProfileError(f"{path}: {exc}") from exc

    def resolve(self, query: Mapping[str, str]) -> AgentProfile:
        name = query.get("profile", "default")
        base = self.profiles.get(name)
        if base is None:
            raise ProfileError(f"unknown profile {name!r}; known: {sorted(self.profiles)}")
        overrides: dict[str, Any] = {}
        for param, (field_name, parse) in QUERY_FIELDS.items():
            if param in query:
                try:
                    overrides[field_name] = parse(query[param])
                except ValueError as exc:
                    raise ProfileError(f"query parameter {param} is invalid") from exc
        if not overrides:
            return base
        try:
            profile = AgentProfile.model_validate({**base.model_dump(), **overrides})
        except ValidationError as exc:
            fields = ", ".join(".".join(str(p) for p in e["loc"]) for e in exc.errors())
            raise ProfileError(f"query overrides are invalid: {fields}") from exc
        if profile.sample_rate not in RATES:
            raise ProfileError(f"sr must be one of {RATES}")
        return profile
