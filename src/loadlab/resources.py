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
import os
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


_SCOPES: dict[str, Path] = {}


def _scope(cid: str) -> Path:
    """The container's cgroup: under system.slice, or under the slice its `cgroup_parent` names (the isolated
    environment puts each system in a slice of its own, loadlabsingle.slice / loadlabthree.slice)."""
    if cid in _SCOPES:
        return _SCOPES[cid]
    d = CGROUP_ROOT / f"docker-{cid}.scope"
    if not d.is_dir():
        d = next(CGROUP_ROOT.parent.glob(f"*.slice/docker-{cid}.scope"), d)
    _SCOPES[cid] = d
    return d


def read(cid: str) -> dict[str, int] | None:
    """Raw counters of one container, or None if it is gone."""
    d = _scope(cid)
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


CLK_TCK = os.sysconf("SC_CLK_TCK")


def read_group(pgid: int) -> dict[str, int] | None:
    """Raw counters of a host process group (e.g. a backend and the ffmpeg processes it starts), or None if gone.

    CPU includes reaped children (cutime/cstime): a short ffmpeg run that exited between two samples is still
    counted, in its parent's counters. Memory is the group's PSS. There is no CPU pressure for a group.
    """
    cpu_ticks = mem_kib = pids = 0
    for entry in os.listdir("/proc"):
        if not entry.isdigit():
            continue
        try:
            fields = Path(f"/proc/{entry}/stat").read_text().rsplit(")", 1)[1].split()
            if int(fields[2]) != pgid:
                continue
            cpu_ticks += sum(int(f) for f in fields[11:15])  # utime, stime, cutime, cstime
            for line in Path(f"/proc/{entry}/smaps_rollup").read_text().splitlines():
                if line.startswith("Pss:"):
                    mem_kib += int(line.split()[1])
                    break
            pids += 1
        except (OSError, IndexError, ValueError):
            continue
    if pids == 0:
        return None
    usec = cpu_ticks * 1_000_000 // CLK_TCK
    mem = mem_kib * 1024
    return {"cpu_usec": usec, "pressure_usec": 0, "mem": mem, "anon": mem, "inactive_file": 0, "pids": pids}


def sample(
    project: str, out: Path, interval: float, refresh: float = 10.0, hosts: dict[str, int] | None = None
) -> None:
    """Sample until killed. Containers are re-listed every `refresh` seconds, so restarts are picked up.
    `hosts` adds host process groups (name -> process group id), e.g. a backend run outside Docker."""
    ids: dict[str, str] = {}
    listed = 0.0
    prev: dict[str, tuple[float, dict[str, int]]] = {}
    with out.open("a", encoding="utf-8") as fh:
        while True:
            now = time.monotonic()
            if now - listed > refresh:
                ids, listed = containers(project), now
            row: dict[str, Any] = {"ts": round(time.time(), 3)}
            sources: list[tuple[str, str]] = sorted(ids.items())
            sources += [(name, f"pgid:{pgid}") for name, pgid in sorted((hosts or {}).items())]
            for service, cid in sources:
                raw = read_group(int(cid[5:])) if cid.startswith("pgid:") else read(cid)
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
    result = {
        "sut": sut,
        "by_calls_in_flight": levels,
        "marginal": marginal,
        "cpu_seconds_per_call": cpu_seconds_per_call(samples, calls, services),
    }
    (out_dir / "resources.json").write_text(json.dumps(result, indent=2))
    return result


def cpu_seconds_per_call(
    samples: list[dict[str, Any]], calls: list[dict[str, Any]], services: list[str]
) -> dict[str, Any]:
    """CPU each service spent per call over the whole recording, above its idle rate.

    Catches work that happens after a call ends (a backend assembling and encoding its audio), which the
    per-level averages miss. Idle rate: the samples before the first call. Work = total CPU-seconds minus
    idle rate x recording length; per call = work / calls that ran (a dispatch refused at capacity did not).
    """
    ran = [c for c in calls if c.get("outcome") != "rejected"]
    if not samples or not ran:
        return {}
    first = min(c["launched_at"] for c in ran)
    out: dict[str, Any] = {"calls": len(ran)}
    for svc in services:
        rows = [s for s in samples if svc in s]
        if len(rows) < 2:
            continue
        total = 0.0
        for before, after in zip(rows, rows[1:], strict=False):
            total += after[svc]["cores"] * (after["ts"] - before["ts"])
        idle_rows = [r[svc]["cores"] for r in rows if r["ts"] < first]
        idle = statistics.fmean(idle_rows) if idle_rows else 0.0
        span = rows[-1]["ts"] - rows[0]["ts"]
        work = max(0.0, total - idle * span)
        out[svc] = {
            "idle_cores": round(idle, 3),
            "work_cpu_s": round(work, 1),
            "per_call_cpu_s": round(work / len(ran), 2),
        }
    return out
