"""Per-container CPU, memory and CPU pressure, read straight from cgroup v2, for a compose project's containers.

    loadlab resources sample --project loadlab-iso --out out/iso/run/resources.jsonl
    loadlab resources summarize --out out/iso/run

Why not cAdvisor: no cAdvisor release (0.49-0.53) reads Docker 29's containerd image store, so it reports no
containers there. The cgroup files are what cAdvisor reads anyway, and reading them costs next to nothing.

`sample` writes one JSON line per interval: for each compose service, CPU in cores over the interval, memory (current,
anon, and working set = current - inactive_file, which is what the OOM limit and `docker stats` count), processes, and
CPU pressure (`some`, the share of the interval in which runnable tasks waited for a CPU). `summarize` joins the
samples with the driver's `calls.jsonl`: averages per number of calls in flight, and the marginal cost per call.
"""

from __future__ import annotations

import json
import statistics
import subprocess
import time
from collections import defaultdict
from pathlib import Path
from typing import Any

CGROUP_ROOT = Path("/sys/fs/cgroup/system.slice")


def containers(project: str) -> dict[str, str]:
    """service -> full container id, for the project's running containers."""
    out = subprocess.run(
        [
            "docker",
            "ps",
            "--no-trunc",
            "--filter",
            f"label=com.docker.compose.project={project}",
            "--format",
            '{{.ID}} {{.Label "com.docker.compose.service"}}',
        ],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    found: dict[str, str] = {}
    for line in out.splitlines():
        cid, _, service = line.partition(" ")
        if cid and service:
            found[service] = cid
    return found


def _kv(path: Path) -> dict[str, int]:
    values: dict[str, int] = {}
    for line in path.read_text().splitlines():
        key, _, value = line.partition(" ")
        if value.isdigit():
            values[key] = int(value)
    return values


def _pressure_some_total(path: Path) -> int:
    for line in path.read_text().splitlines():
        if line.startswith("some "):
            return int(line.rsplit("total=", 1)[1])
    return 0


def read(cid: str) -> dict[str, int] | None:
    """Raw counters of one container, or None if it is gone."""
    d = CGROUP_ROOT / f"docker-{cid}.scope"
    try:
        mem = _kv(d / "memory.stat")
        return {
            "cpu_usec": _kv(d / "cpu.stat")["usage_usec"],
            "pressure_usec": _pressure_some_total(d / "cpu.pressure"),
            "mem": int((d / "memory.current").read_text()),
            "anon": mem.get("anon", 0),
            "inactive_file": mem.get("inactive_file", 0),
            "pids": int((d / "pids.current").read_text()),
        }
    except (OSError, KeyError, ValueError):
        return None


def sample(project: str, out: Path, interval: float, refresh: float = 10.0) -> None:
    """Sample until killed. Containers are re-listed every `refresh` seconds, so restarts are picked up."""
    ids: dict[str, str] = {}
    listed = 0.0
    prev: dict[str, tuple[float, dict[str, int]]] = {}
    with out.open("a", encoding="utf-8") as fh:
        while True:
            now = time.monotonic()
            if now - listed > refresh:
                ids, listed = containers(project), now
            row: dict[str, Any] = {"ts": round(time.time(), 3)}
            for service, cid in sorted(ids.items()):
                raw = read(cid)
                if raw is None:
                    continue
                before = prev.get(cid)
                prev[cid] = (now, raw)
                if before is None:
                    continue
                dt = now - before[0]
                row[service] = {
                    "cores": round((raw["cpu_usec"] - before[1]["cpu_usec"]) / 1e6 / dt, 4),
                    "cpu_pressure": round((raw["pressure_usec"] - before[1]["pressure_usec"]) / 1e6 / dt, 4),
                    "mem_mib": round(raw["mem"] / 2**20, 1),
                    "ws_mib": round((raw["mem"] - raw["inactive_file"]) / 2**20, 1),
                    "anon_mib": round(raw["anon"] / 2**20, 1),
                    "pids": raw["pids"],
                }
            if len(row) > 1:
                fh.write(json.dumps(row, separators=(",", ":")) + "\n")
                fh.flush()
            time.sleep(max(0.0, interval - (time.monotonic() - now)))


def in_flight(calls: list[dict[str, Any]], ts: float) -> int:
    return sum(
        1
        for c in calls
        if c["launched_at"] <= ts <= (c.get("finished_at") or float("inf")) and c["outcome"] != "rejected"
    )


def _mean(values: list[float]) -> float:
    return round(statistics.fmean(values), 3) if values else 0.0


def load_calls(out_dir: Path) -> list[dict[str, Any]]:
    """The driver's call rows; for runs started elsewhere (the backend UI), the mock AUT's records instead."""
    path = out_dir / "calls.jsonl"
    if path.exists():
        return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]
    rows = []
    for line in (out_dir / "aut-calls.jsonl").read_text().splitlines():
        if line.strip():
            rec = json.loads(line)
            rows.append({"launched_at": rec["started_at"], "finished_at": rec["ended_at"], "outcome": "aut"})
    return rows


def summarize(out_dir: Path, sut: list[str]) -> dict[str, Any]:
    """Average resources per number of calls in flight, and the marginal cost per call of the SUT services."""
    calls = load_calls(out_dir)
    samples = [
        json.loads(line) for line in (out_dir / "resources.jsonl").read_text().splitlines() if line.strip()
    ]
    by_level: dict[int, list[dict[str, Any]]] = defaultdict(list)
    for s in samples:
        by_level[in_flight(calls, s["ts"])].append(s)
    services = sorted({k for s in samples for k in s if k != "ts"})
    levels: dict[str, Any] = {}
    for level, rows in sorted(by_level.items()):
        per: dict[str, Any] = {}
        for svc in services:
            vals = [r[svc] for r in rows if svc in r]
            if not vals:
                continue
            per[svc] = {
                "cores": _mean([v["cores"] for v in vals]),
                "cores_max": round(max(v["cores"] for v in vals), 3),
                "cpu_pressure": _mean([v["cpu_pressure"] for v in vals]),
                "ws_mib": _mean([v["ws_mib"] for v in vals]),
                "ws_mib_max": round(max(v["ws_mib"] for v in vals), 1),
                "pids_max": max(v["pids"] for v in vals),
            }
        present = [s for s in sut if s in per]
        per["sut_total"] = {
            "cores": round(sum(per[s]["cores"] for s in present), 3),
            "ws_mib": round(sum(per[s]["ws_mib"] for s in present), 1),
        }
        levels[str(level)] = {"samples": len(rows), **per}
    # Marginal cost: a least-squares line through (calls in flight, SUT total) over every level that has samples.
    points = [(int(k), v["sut_total"]["cores"], v["sut_total"]["ws_mib"]) for k, v in levels.items()]
    marginal: dict[str, float | None] = {"cores_per_call": None, "mib_per_call": None}
    if len({p[0] for p in points}) >= 2:
        xs = [p[0] for p in points]
        mx = statistics.fmean(xs)
        den = sum((x - mx) ** 2 for x in xs)
        for key, idx in (("cores_per_call", 1), ("mib_per_call", 2)):
            ys = [p[idx] for p in points]
            my = statistics.fmean(ys)
            marginal[key] = round(sum((x - mx) * (y - my) for x, y in zip(xs, ys, strict=True)) / den, 3)
    result = {"sut": sut, "by_calls_in_flight": levels, "marginal": marginal}
    (out_dir / "resources.json").write_text(json.dumps(result, indent=2))
    return result
