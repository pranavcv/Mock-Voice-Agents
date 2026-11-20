"""Latency distributions, written the way people quote latencies: a median and a p95.

Real provider latency is right-skewed (most requests are quick, a few are slow), which a log-normal captures with two
numbers. A mock that answers instantly understates how many requests, sockets and buffers each call holds open at
once, so every fake delay in loadlab is drawn from one of these.
"""

from __future__ import annotations

import math
import random

from pydantic import BaseModel, ConfigDict, model_validator

Z95 = 1.6448536269514722  # standard normal quantile at 0.95


class LogNormal(BaseModel):
    """Milliseconds. `p95_ms == median_ms` gives a constant."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    median_ms: float
    p95_ms: float
    max_ms: float | None = None

    @model_validator(mode="after")
    def _check(self) -> LogNormal:
        if self.median_ms < 0:
            raise ValueError("median_ms must be >= 0")
        if self.p95_ms < self.median_ms:
            raise ValueError("p95_ms must be >= median_ms")
        if self.max_ms is not None and self.max_ms < self.median_ms:
            raise ValueError("max_ms must be >= median_ms")
        return self

    def sample_ms(self, rng: random.Random) -> float:
        if self.median_ms == 0:
            return 0.0
        sigma = math.log(self.p95_ms / self.median_ms) / Z95
        value = self.median_ms * math.exp(sigma * rng.gauss(0.0, 1.0))
        return min(value, self.max_ms) if self.max_ms is not None else value

    def sample_s(self, rng: random.Random) -> float:
        return self.sample_ms(rng) / 1000.0


def constant(ms: float) -> LogNormal:
    return LogNormal(median_ms=ms, p95_ms=ms)
