"""Mock AUT behaviour profiles.

A profile is a named set of knobs in `profiles/aut.yaml`. The bridge dials the AUT URL configured in the backend
verbatim (query string included), so one mock-aut deployment can play many different agents:

    wss://loadlab.example/ws?profile=realistic&sr=24000&turns=4-8&events=firehose

Query parameters override the named profile's fields; anything not listed in `QUERY_FIELDS` is ignored. A bad value
fails the handshake with 400, which the bridge reports as `connect_failed` (loud, which is what we want for a typo).
"""

from __future__ import annotations

from collections.abc import Mapping
from enum import StrEnum
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from loadlab.dist import LogNormal


class EventLevel(StrEnum):
    """How much the mock tells the bridge besides audio. Every level sends what the bridge acts on."""

    NONE = (
        "none"  # call.started, speech.interrupted, call.ended only: nva falls back to its own STT transcript
    )
    MINIMAL = "minimal"  # + transcript.final for both roles
    REALISTIC = "realistic"  # + agent.state, speech.*, tool.*, turn.metrics, usage: about what Vapi sends
    FIREHOSE = "firehose"  # + llm.output per token, transcript.partial every 200 ms, tts.progress, user.state


class Silence(StrEnum):
    NONE = "none"  # send nothing between utterances (most agents)
    FILL = "fill"  # send zeros between utterances: continuous downlink, the worst case for the bridge


class Chaos(BaseModel):
    """Fault injection, as probabilities per call (0-1). All off by default."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    handshake_503: float = Field(default=0.0, ge=0, le=1)
    slow_accept: float = Field(default=0.0, ge=0, le=1)
    slow_accept_s: float = Field(default=35.0, ge=0)  # above the bridge's BRIDGE_CONNECT_TIMEOUT_SECONDS (30)
    drop: float = Field(default=0.0, ge=0, le=1)  # close the socket abruptly at a random point
    drop_after_s: tuple[float, float] = (10.0, 60.0)
    malformed: float = Field(
        default=0.0, ge=0, le=1
    )  # a non-JSON text frame and an unknown event type mid-call
    odd_frames: bool = False  # random 7-33 ms frames instead of fixed ones
    burst: bool = False  # send each utterance as fast as the socket takes it (breaks barge-in, on purpose)


class AutProfile(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str = "default"
    sample_rate: int = Field(default=16000, ge=8000, le=48000)
    greet: bool = True
    # The AUT hangs up (call.ended aut_ended) after a number of its own turns drawn from this range.
    # (0, 0) never hangs up: nva ends the call (end_call, max turns, max duration).
    turns: tuple[int, int] = (0, 0)
    think: LogNormal = LogNormal(median_ms=700, p95_ms=1600, max_ms=4000)
    tool_call_p: float = Field(default=0.15, ge=0, le=1)
    tool_latency: LogNormal = LogNormal(median_ms=400, p95_ms=1500, max_ms=4000)
    events: EventLevel = EventLevel.REALISTIC
    silence: Silence = Silence.NONE
    buckets: dict[str, float] = Field(
        default_factory=lambda: {"short": 0.25, "medium": 0.5, "long": 0.2, "monologue": 0.05}
    )
    endpoint_ms: int = Field(default=700, ge=100, le=5000)
    vad_start_ms: int = Field(default=150, ge=20, le=2000)
    barge_in_ms: int = Field(default=300, ge=20, le=5000)
    reprompt_after_s: float = Field(default=8.0, ge=1)
    max_reprompts: int = Field(default=3, ge=0)
    frame_ms: int = Field(default=20, ge=5, le=200)
    lead_ms: int = Field(default=100, ge=0, le=2000)
    chaos: Chaos = Chaos()

    @field_validator("turns")
    @classmethod
    def _turns(cls, v: tuple[int, int]) -> tuple[int, int]:
        lo, hi = v
        if lo < 0 or hi < lo:
            raise ValueError("turns must be lo-hi with 0 <= lo <= hi")
        return v

    @model_validator(mode="after")
    def _buckets(self) -> AutProfile:
        allowed = {"short", "medium", "long", "monologue"}
        if not self.buckets or set(self.buckets) - allowed or sum(self.buckets.values()) <= 0:
            raise ValueError(f"buckets must be weights over {sorted(allowed)} with a positive sum")
        return self


class ProfileError(ValueError):
    pass


def _range(raw: str) -> tuple[int, int]:
    lo, sep, hi = raw.partition("-")
    return (int(lo), int(hi if sep else lo))


# query parameter -> (profile field, parser)
QUERY_FIELDS: dict[str, tuple[str, Any]] = {
    "sr": ("sample_rate", int),
    "greet": ("greet", lambda s: s.lower() in {"1", "true", "yes"}),
    "turns": ("turns", _range),
    "events": ("events", EventLevel),
    "silence": ("silence", Silence),
    "tool_p": ("tool_call_p", float),
    "think_ms": (
        "think",
        lambda s: LogNormal(median_ms=float(s), p95_ms=float(s) * 2.3, max_ms=float(s) * 6),
    ),
    "endpoint_ms": ("endpoint_ms", int),
    "frame_ms": ("frame_ms", int),
}


class ProfileBook:
    def __init__(self, profiles: Mapping[str, AutProfile]) -> None:
        if "default" not in profiles:
            profiles = {**profiles, "default": AutProfile()}
        self.profiles = dict(profiles)

    @classmethod
    def from_yaml(cls, path: Path) -> ProfileBook:
        raw = yaml.safe_load(path.read_text()) or {}
        try:
            return cls({name: AutProfile(name=name, **(body or {})) for name, body in raw.items()})
        except ValidationError as exc:
            raise ProfileError(f"{path}: {exc}") from exc

    def resolve(self, query: Mapping[str, str]) -> tuple[AutProfile, int | None]:
        """The profile for a connection, and the seed if one was given (`seed=`)."""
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
        seed: int | None = None
        if "seed" in query:
            try:
                seed = int(query["seed"])
            except ValueError as exc:
                raise ProfileError("query parameter seed must be an integer") from exc
        if not overrides:
            return base, seed
        try:
            return AutProfile.model_validate({**base.model_dump(), **overrides}), seed
        except ValidationError as exc:
            fields = ", ".join(".".join(str(p) for p in e["loc"]) for e in exc.errors())
            raise ProfileError(f"query overrides are invalid: {fields}") from exc
