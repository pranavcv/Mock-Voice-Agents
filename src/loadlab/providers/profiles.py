"""Fake-provider behaviour profiles, chosen per request by the `model` name.

The backend lets you set each stage's model, and nva sends it on every request, so one fake-openai deployment can
serve a fast, a slow and a flaky provider side by side:

    profiles:
      default: {}
      slow: {llm_ttft: {median_ms: 1200, p95_ms: 3000, max_ms: 4500}}
    models:
      loadlab-llm-slow: slow

A model name in `models` picks that profile, a model name equal to a profile name picks it, anything else
(`gpt-4o-mini`, `whisper-1`, ...) gets `default`. So real model names work unchanged.
"""

from __future__ import annotations

from pathlib import Path

import yaml
from aiohttp import web
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from loadlab.dist import LogNormal

# nva's OpenAI client reads with a 5 s timeout between bytes and max_retries=0 (infra/clients.py,
# pipeline/providers.py): keep normal delays well under it; only the `slow` fault goes near or past it.
NVA_READ_TIMEOUT_S = 5.0


class ClientGone(Exception):
    """The client closed a streaming response mid-way (nva cancels TTS when speech is cut or the call ends).
    Normal client behaviour: counted as `client_closed`, not as a server error."""

    def __init__(self, response: web.StreamResponse) -> None:
        super().__init__("client closed the stream")
        self.response = response


class ProviderProfile(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str = "default"
    # LLM
    llm_ttft: LogNormal = LogNormal(median_ms=450, p95_ms=1200, max_ms=4000)
    llm_tokens_per_s: tuple[float, float] = (40.0, 80.0)
    reply_buckets: dict[str, float] = Field(
        default_factory=lambda: {"short": 0.35, "medium": 0.55, "long": 0.1}
    )
    end_call_after_turns: int = Field(default=6, ge=1)  # persona turns before end_call may be emitted
    end_call_p: float = Field(default=0.15, ge=0, le=1)  # per persona turn after that
    goal_achieved_p: float = Field(default=0.6, ge=0, le=1)
    # TTS
    tts_ttfb: LogNormal = LogNormal(median_ms=200, p95_ms=400, max_ms=2000)
    tts_speed_x: float = Field(default=4.0, gt=0)  # audio streamed this many times faster than real time
    tts_chunk_ms: int = Field(default=100, ge=10, le=1000)
    # STT (batch: one request per VAD segment)
    stt_base: LogNormal = LogNormal(median_ms=150, p95_ms=450, max_ms=3000)
    stt_per_audio_s_ms: float = Field(default=50.0, ge=0)
    # Faults, as probabilities per request
    error_p: float = Field(default=0.0, ge=0, le=1)
    error_statuses: tuple[int, ...] = (500, 429)
    slow_p: float = Field(default=0.0, ge=0, le=1)
    slow_extra: LogNormal = LogNormal(median_ms=3000, p95_ms=6000, max_ms=8000)

    @model_validator(mode="after")
    def _check(self) -> ProviderProfile:
        lo, hi = self.llm_tokens_per_s
        if lo <= 0 or hi < lo:
            raise ValueError("llm_tokens_per_s must be lo,hi with 0 < lo <= hi")
        if any(not 400 <= s <= 599 for s in self.error_statuses):
            raise ValueError("error_statuses must be HTTP error codes")
        return self


class ProviderBook:
    def __init__(self, profiles: dict[str, ProviderProfile], models: dict[str, str] | None = None) -> None:
        self.profiles = {"default": ProviderProfile(), **profiles}
        self.models = dict(models or {})
        unknown = {p for p in self.models.values() if p not in self.profiles}
        if unknown:
            raise ValueError(f"models map to unknown profiles {sorted(unknown)}")

    @classmethod
    def from_yaml(cls, path: Path) -> ProviderBook:
        raw = yaml.safe_load(path.read_text()) or {}
        try:
            profiles = {
                n: ProviderProfile(name=n, **(b or {})) for n, b in (raw.get("profiles") or {}).items()
            }
        except ValidationError as exc:
            raise ValueError(f"{path}: {exc}") from exc
        return cls(profiles, raw.get("models") or {})

    def for_model(self, model: object) -> ProviderProfile:
        name = model if isinstance(model, str) else ""
        return self.profiles.get(self.models.get(name, name), self.profiles["default"])
