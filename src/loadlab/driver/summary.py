"""Per-step numbers from the driver's call rows (and, in `verify`, the mock AUT's records and S3 checks)."""

from __future__ import annotations

import statistics
from collections import Counter, defaultdict
from collections.abc import Iterable
from datetime import datetime
from typing import Any

# What a healthy call ends with. Anything else is counted, and a step's success rate only counts these.
HEALTHY_REASONS = {"goal_reached", "goal_not_reached", "aut_ended_the_call", "max_turns", "max_duration"}


def pct(values: Iterable[float], q: float) -> float | None:
    data = sorted(v for v in values if v is not None)
    if not data:
        return None
    if len(data) == 1:
        return round(data[0], 3)
    k = (len(data) - 1) * q
    lo, hi = int(k), min(int(k) + 1, len(data) - 1)
    return round(data[lo] + (data[hi] - data[lo]) * (k - lo), 3)


def iso_to_epoch(value: Any) -> float | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def healthy(row: dict[str, Any]) -> bool:
    return (
        row.get("outcome") == "report"
        and row.get("status") == "completed"
        and row.get("ended_reason") in HEALTHY_REASONS
    )


def summarize_rows(rows: list[dict[str, Any]]) -> dict[str, Any]:
    first_audio = [t - r["launched_at"] for r in rows if (t := iso_to_epoch(r.get("started_at"))) is not None]
    joins: dict[str, list[float]] = defaultdict(list)
    for r in rows:
        for identity, s in (r.get("joined_s") or {}).items():
            joins[identity].append(s)
    finished = [r for r in rows if r.get("outcome") != "running"]
    out: dict[str, Any] = {
        "calls": len(rows),
        "finished": len(finished),
        "healthy": sum(1 for r in finished if healthy(r)),
        "success_rate": round(sum(1 for r in finished if healthy(r)) / len(finished), 4)
        if finished
        else None,
        "outcomes": dict(Counter(r.get("outcome") for r in rows)),
        "ended_reasons": dict(Counter(r.get("ended_reason") for r in rows if r.get("ended_reason"))),
        "bridge_end_causes": dict(
            Counter(r.get("bridge_end_cause") for r in rows if r.get("bridge_end_cause"))
        ),
        "report_auth_failures": sum(1 for r in rows if r.get("auth_ok") is False),
        "launch_to_first_audio_s": {"p50": pct(first_audio, 0.5), "p95": pct(first_audio, 0.95)},
        "join_s": {i: {"p50": pct(v, 0.5), "p95": pct(v, 0.95)} for i, v in sorted(joins.items())},
        "duration_s": {
            "p50": pct([r["duration_ms"] / 1000 for r in rows if r.get("duration_ms")], 0.5),
            "max": pct([r["duration_ms"] / 1000 for r in rows if r.get("duration_ms")], 1.0),
        },
        "turns_p50": pct([r["turns"] for r in rows if r.get("turns") is not None], 0.5),
    }
    return out


def summarize(rows: list[dict[str, Any]], *, started: float, ended: float) -> dict[str, Any]:
    by_step: dict[int, list[dict[str, Any]]] = defaultdict(list)
    for r in rows:
        by_step[r["step"]].append(r)
    return {
        "started_at": started,
        "ended_at": ended,
        "overall": summarize_rows(rows),
        "steps": {
            str(step): {"target": items[0]["target"], **summarize_rows(items)}
            for step, items in sorted(by_step.items())
        },
    }


def median(values: list[float]) -> float | None:
    return round(statistics.median(values), 3) if values else None
