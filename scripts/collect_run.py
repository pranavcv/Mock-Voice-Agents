"""Copy everything about a backend-mode run into its run folder, so the test can be revisited later.

Usage:
  uv run python scripts/collect_run.py <run_dir> --label L --system single|multi --agent NAME \
      --test-run <uuid> [--test-run <uuid> ...] [--window HH:MM:SS HH:MM:SS] [--idle HH:MM:SS HH:MM:SS] \
      [--date 2026-11-21] [--recordings] [--note TEXT]

Writes into <run_dir>:
  items.json            the backend's test_run_items rows (status, metadata, task_output) and test_runs rows
  reports/<item>.json   each call's stored end-of-call report (MinIO)
  recordings/           each call's session MP3 and denoised MP3 (only with --recordings)
  objects.txt           every MinIO object stored for the calls (key and size)
  logs/backend.log      backend log lines that mention the calls (all .isolated/backend-*.log files)
  logs/<container>.log  worker log lines that mention the calls (containers that still exist)
  cpu-window.json       CPU-seconds above idle per container over --window, and peak memory
And appends one line to out/iso/LEDGER.jsonl and a row to out/iso/LEDGER.md.

Never prints secrets: the MinIO keys are read from ../combat-ai-core/.env into the child process only.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import statistics
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BACKEND_ENV = ROOT.parent / "combat-ai-core" / ".env"
PG = ["docker", "exec", "combat-ai-core-postgres-1", "psql", "-U", "postgres", "-d", "tenant1", "-Atc"]
ORG_PROJECT = "209e6698-e3ef-4d88-bf76-228245396d2e/de4cba6e-7bb8-4cfd-ba13-6744e7ac86f6"
BUCKET = "dev-bucket"
MINIO_HOST = "127.0.0.1:9003"
CONTAINERS = ("loadlab-iso-nva-1", "loadlab-iso-bridge-1", "loadlab-iso-recorder-1", "loadlab-iso-single-1")


def sql(query: str) -> str:
    return subprocess.run([*PG, query], capture_output=True, text=True, check=True).stdout.strip()


def minio_env() -> dict[str, str]:
    values: dict[str, str] = {}
    for line in BACKEND_ENV.read_text().splitlines():
        key, _, value = line.partition("=")
        if key in ("S3_ACCESS_KEY_ID", "S3_SECRET_ACCESS_KEY"):
            values[key] = value.strip().strip('"')
    url = f"http://{values['S3_ACCESS_KEY_ID']}:{values['S3_SECRET_ACCESS_KEY']}@{MINIO_HOST}"
    return {**os.environ, "MC_HOST_l": url}


def mc(args: list[str], out: Path | None = None) -> str:
    cmd = ["docker", "run", "--rm", "--network", "host", "-e", "MC_HOST_l", "minio/mc", *args]
    if out is not None:
        with out.open("wb") as fh:
            subprocess.run(cmd, stdout=fh, stderr=subprocess.DEVNULL, env=minio_env(), check=False)
        return ""
    return subprocess.run(cmd, capture_output=True, text=True, env=minio_env(), check=False).stdout


def utc(day: str, hms: str) -> float:
    return dt.datetime.fromisoformat(f"{day}T{hms}+00:00").timestamp()


def cpu_window(run_dir: Path, day: str, window: list[str], idle: list[str] | None) -> dict[str, object]:
    rows = [json.loads(line) for line in (run_dir / "resources.jsonl").open()]
    start, end = utc(day, window[0]), utc(day, window[1])
    i0, i1 = (utc(day, idle[0]), utc(day, idle[1])) if idle else (None, None)
    out: dict[str, object] = {"window_utc": window, "idle_utc": idle, "containers": {}}
    keys = sorted({k for r in rows for k in r if k != "ts"})
    for key in keys:
        series = [(r["ts"], r[key]["cores"], r[key].get("ws_mib") or 0.0) for r in rows if key in r]
        inside = [(t, c, m) for t, c, m in series if start <= t <= end]
        if len(inside) < 2:
            continue
        total = sum(c * (b[0] - a[0]) for a, b in zip(inside, inside[1:], strict=False) for c in [b[1]])
        idle_cores = [c for t, c, _ in series if i0 is not None and i1 is not None and i0 <= t <= i1]
        base = statistics.mean(idle_cores) if idle_cores else 0.0
        out["containers"][key] = {  # type: ignore[index]
            "cpu_s_above_idle": round(total - base * (inside[-1][0] - inside[0][0]), 1),
            "cpu_s_total": round(total, 1),
            "idle_cores": round(base, 3),
            "peak_cores": round(max(c for _, c, _ in inside), 2),
            "peak_ws_mib": round(max(m for _, _, m in inside)),
        }
    return out


def grep_logs(ids: list[str], sources: list[tuple[str, list[str]]], dest: Path) -> dict[str, int]:
    """Write lines that mention any of the ids. `sources` is (name, command-producing-lines)."""
    counts: dict[str, int] = {}
    dest.mkdir(exist_ok=True)
    for name, cmd in sources:
        proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
        lines = [ln for ln in (proc.stdout + proc.stderr).splitlines() if any(i in ln for i in ids)]
        if lines:
            (dest / f"{name}.log").write_text("\n".join(lines) + "\n")
        counts[name] = len(lines)
    return counts


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("run_dir", type=Path)
    ap.add_argument("--label", required=True)
    ap.add_argument("--system", required=True, choices=["single", "multi"])
    ap.add_argument("--agent", required=True)
    ap.add_argument("--test-run", action="append", default=[], dest="test_runs")
    ap.add_argument("--window", nargs=2)
    ap.add_argument("--idle", nargs=2)
    ap.add_argument("--date", default="2026-11-21")
    ap.add_argument("--recordings", action="store_true")
    ap.add_argument("--note", default="")
    a = ap.parse_args()
    run_dir: Path = a.run_dir.resolve()
    run_dir.mkdir(parents=True, exist_ok=True)

    runs_sql = ",".join(f"'{r}'" for r in a.test_runs)
    items = json.loads(
        sql(
            f"select coalesce(json_agg(row_to_json(i) order by i.created_at),'[]') from test_run_items i where i.run_id in ({runs_sql})"
        )
    )
    runs = json.loads(
        sql(f"select coalesce(json_agg(row_to_json(r)),'[]') from test_runs r where r.id in ({runs_sql})")
    )
    (run_dir / "items.json").write_text(
        json.dumps({"test_runs": runs, "items": items}, indent=1, default=str)
    )
    ids = [i["id"] for i in items]

    (run_dir / "reports").mkdir(exist_ok=True)
    listing = []
    for item in ids:
        mc(["cat", f"l/{BUCKET}/voice-audio/{ORG_PROJECT}/{item}.json"], run_dir / "reports" / f"{item}.json")
        listing.append(mc(["ls", "--recursive", f"l/{BUCKET}/voice-audio/{ORG_PROJECT}/{item}"]).strip())
        if a.recordings:
            (run_dir / "recordings").mkdir(exist_ok=True)
            for suffix in (".mp3", "_denoised.mp3"):
                mc(
                    ["cat", f"l/{BUCKET}/voice-audio/{ORG_PROJECT}/{item}{suffix}"],
                    run_dir / "recordings" / f"{item}{suffix}",
                )
    (run_dir / "objects.txt").write_text("\n".join(x for x in listing if x) + "\n")

    backend_logs = sorted(str(p) for p in (ROOT / ".isolated").glob("backend-*.log*"))
    sources: list[tuple[str, list[str]]] = (
        [("backend", ["grep", "-h", "-v", "^query:", *backend_logs])] if backend_logs else []
    )
    for c in CONTAINERS:
        sources.append((c.removeprefix("loadlab-iso-").removesuffix("-1"), ["docker", "logs", c]))
    log_counts = grep_logs(ids, sources, run_dir / "logs")

    cpu = (
        cpu_window(run_dir, a.date, a.window, a.idle)
        if a.window and (run_dir / "resources.jsonl").exists()
        else None
    )
    if cpu:
        (run_dir / "cpu-window.json").write_text(json.dumps(cpu, indent=1))

    outcome = {}
    for i in items:
        outcome[i["run_status"]] = outcome.get(i["run_status"], 0) + 1
    entry = {
        "label": a.label,
        "dir": run_dir.name,
        "system": a.system,
        "agent": a.agent,
        "test_runs": a.test_runs,
        "calls": len(items),
        "outcome": outcome,
        "durations_ms": [i["metadata"].get("voice_duration_ms") for i in items],
        "cpu_s_above_idle": {k: v["cpu_s_above_idle"] for k, v in (cpu or {}).get("containers", {}).items()},  # type: ignore[union-attr]
        "log_lines": log_counts,
        "note": a.note,
        "collected_at": dt.datetime.now(dt.UTC).isoformat(timespec="seconds"),
    }
    ledger = run_dir.parent
    with (ledger / "LEDGER.jsonl").open("a") as fh:
        fh.write(json.dumps(entry) + "\n")
    md = ledger / "LEDGER.md"
    if not md.exists():
        md.write_text(
            "# Run ledger\n\nOne row per collected run. Details in each run folder (items.json, reports/, logs/, cpu-window.json).\n\n"
            "| label | folder | system | agent | calls | outcome | CPU-s above idle (key containers) | note |\n|---|---|---|---|---|---|---|---|\n"
        )
    keep = {
        k: v
        for k, v in entry["cpu_s_above_idle"].items()
        if k in ("single", "nva", "bridge", "recorder", "livekit", "backend")
    }
    with md.open("a") as fh:
        fh.write(
            f"| {a.label} | {run_dir.name} | {a.system} | {a.agent} | {len(items)} | {outcome} | {keep} | {a.note} |\n"
        )
    print(json.dumps(entry))


if __name__ == "__main__":
    main()
