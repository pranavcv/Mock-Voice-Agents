"""How fast the mock models answer, chosen per request by the `model` name.

    profiles:
      fast: {llm_ttft: {median_ms: 150, p95_ms: 300}}
    models:
      loadlab-fast: fast

A model name listed under `models` picks that profile, a model name equal to a profile name picks it, and anything
else (`gpt-4o-mini`, `nova-3`, `sonic-2`, ...) gets `default`, so real model names work unchanged.
"""

from __future__ import annotations

from pathlib import Path

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from loadlab.dist import LogNormal


class ModelProfile(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str = "default"
    # LLM
    llm_ttft: LogNormal = LogNormal(median_ms=450, p95_ms=1200, max_ms=4000)
    llm_tokens_per_s: tuple[float, float] = (40.0, 80.0)
    reply_buckets: dict[str, float] = Field(
        default_factory=lambda: {"short": 0.35, "medium": 0.55, "long": 0.1}
    )
    end_call_after_turns: int = Field(default=6, ge=1)  # assistant turns before end_call may be emitted
    end_call_p: float = Field(default=0.15, ge=0, le=1)  # per turn after that
    goal_achieved_p: float = Field(default=0.6, ge=0, le=1)
    # TTS
    tts_ttfb: LogNormal = LogNormal(median_ms=200, p95_ms=400, max_ms=2000)
    tts_speed_x: float = Field(default=4.0, gt=0)  # audio is sent this many times faster than it plays
    tts_chunk_ms: int = Field(default=100, ge=10, le=1000)
    # STT
    stt_base: LogNormal = LogNormal(median_ms=150, p95_ms=450, max_ms=3000)  # batch: per request
    stt_per_audio_s_ms: float = Field(default=50.0, ge=0)  # batch: per second of audio
    stt_endpoint_ms: int = Field(default=600, ge=100, le=3000)  # streaming: quiet that closes a segment

    @model_validator(mode="after")
    def _check(self) -> ModelProfile:
        lo, hi = self.llm_tokens_per_s
        if lo <= 0 or hi < lo:
            raise ValueError("llm_tokens_per_s must be lo,hi with 0 < lo <= hi")
        return self


class ProfileBook:
    def __init__(self, profiles: dict[str, ModelProfile], models: dict[str, str] | None = None) -> None:
        self.profiles = {"default": ModelProfile(), **profiles}
        self.models = dict(models or {})
        unknown = {p for p in self.models.values() if p not in self.profiles}
        if unknown:
            raise ValueError(f"models map to unknown profiles {sorted(unknown)}")

    @classmethod
    def from_yaml(cls, path: Path) -> ProfileBook:
        raw = yaml.safe_load(path.read_text()) or {}
        try:
            profiles = {n: ModelProfile(name=n, **(b or {})) for n, b in (raw.get("profiles") or {}).items()}
        except ValidationError as exc:
            raise ValueError(f"{path}: {exc}") from exc
        return cls(profiles, raw.get("models") or {})

    def for_model(self, model: object) -> ModelProfile:
        name = model if isinstance(model, str) else ""
        return self.profiles.get(self.models.get(name, name), self.profiles["default"])
