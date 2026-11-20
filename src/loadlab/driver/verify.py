"""Post-run checks: join the driver's calls with the mock AUT's records and with the recordings in S3.

    loadlab verify --out out/ramp-1 --aut-records out/aut-calls.jsonl --s3-bucket <bucket> [--audible-sample 10]

Per step it adds:
- from the mock AUT (joined by `platformSessionId`): persona response latency p50/p95, uplink gaps over 100 ms,
  calls where nva was never heard on the uplink;
- from S3 (`voice-audio/{org}/{project}/{run_id}.mp3`): recording present, size against the call length
  (64 kbps = 8 KB per second), and, for a sample, both stereo channels audible (needs ffmpeg).
Writes `<out>/verify.json`.
"""

from __future__ import annotations

import json
import random
import shutil
import subprocess
from collections import defaultdict
from pathlib import Path
from typing import Any

import numpy as np

from loadlab.driver.summary import pct

MP3_BYTES_PER_S = 8000
AUDIBLE_DBFS = -45.0


def load_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


def latest_rows(path: Path) -> list[dict[str, Any]]:
    """calls.jsonl may hold a run_id once per finish; keep the last."""
    rows: dict[str, dict[str, Any]] = {}
    for row in load_jsonl(path):
        rows[row["run_id"]] = row
    return list(rows.values())


def aut_stats(rows: list[dict[str, Any]], aut: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    by_session = {r["session_id"]: r for r in aut}
    steps: dict[int, dict[str, list[Any]]] = defaultdict(lambda: defaultdict(list))
    for row in rows:
        rec = by_session.get(row.get("platform_session_id") or "")
        s = steps[row["step"]]
        s["matched"].append(rec is not None)
        if rec is None:
            continue
        s["latency"].extend(v / 1000.0 for v in rec.get("persona_latency_ms") or [])
        s["gaps"].append(rec.get("uplink_gaps_over_100ms", 0))
        s["frames"].append(rec.get("uplink_frames", 0))
        s["unheard"].append(rec.get("uplink_speech_s", 0.0) < 0.5)
        s["interruptions"].append(rec.get("interruptions", 0))
        s["pacer_late_ms"].append(rec.get("pacer_max_late_ms", 0.0))
    out: dict[str, dict[str, Any]] = {}
    for step, s in sorted(steps.items()):
        frames = sum(s["frames"]) or 1
        out[str(step)] = {
            "aut_records_matched": f"{sum(s['matched'])}/{len(s['matched'])}",
            "persona_response_s": {
                "p50": pct(s["latency"], 0.5),
                "p95": pct(s["latency"], 0.95),
                "n": len(s["latency"]),
            },
            "uplink_gap_rate": round(sum(s["gaps"]) / frames, 6),
            "calls_persona_never_heard": sum(s["unheard"]),
            "interruptions": sum(s["interruptions"]),
            "mock_pacer_max_late_ms": pct(s["pacer_late_ms"], 1.0),
        }
    return out


def channel_dbfs(mp3: bytes) -> tuple[float, float] | None:
    """Mean level of the left (nva) and right (bridge) channels, via ffmpeg; None when ffmpeg is missing."""
    ffmpeg = shutil.which("ffmpeg")
    if ffmpeg is None:
        return None
    pcm = subprocess.run(
        [ffmpeg, "-loglevel", "error", "-i", "pipe:0", "-f", "s16le", "-ac", "2", "-ar", "16000", "pipe:1"],
        input=mp3,
        capture_output=True,
        check=True,
    ).stdout
    samples = np.frombuffer(pcm[: len(pcm) - len(pcm) % 4], dtype="<i2").reshape(-1, 2).astype(np.float64)
    if samples.size == 0:
        return (-100.0, -100.0)

    def level(x: np.ndarray) -> float:
        rms = float(np.sqrt(np.mean(np.square(x))))
        return 20 * np.log10(rms / 32768.0) if rms > 0 else -100.0

    return (round(level(samples[:, 0]), 1), round(level(samples[:, 1]), 1))


def s3_stats(
    rows: list[dict[str, Any]], bucket: str, org: str, project: str, sample: int, endpoint: str | None
) -> dict[str, dict[str, Any]]:
    import boto3
    from botocore.exceptions import ClientError

    s3 = boto3.client("s3", endpoint_url=endpoint) if endpoint else boto3.client("s3")
    steps: dict[int, dict[str, list[Any]]] = defaultdict(lambda: defaultdict(list))
    reported = [r for r in rows if r.get("outcome") == "report"]
    audible_ids = {r["run_id"] for r in random.Random(0).sample(reported, min(sample, len(reported)))}
    for row in reported:
        key = f"voice-audio/{org}/{project}/{row['run_id']}.mp3"
        s = steps[row["step"]]
        try:
            head = s3.head_object(Bucket=bucket, Key=key)
        except ClientError:
            s["present"].append(False)
            continue
        s["present"].append(True)
        if row.get("duration_ms"):
            s["size_ratio"].append(head["ContentLength"] / (row["duration_ms"] / 1000 * MP3_BYTES_PER_S))
        if row["run_id"] in audible_ids:
            levels = channel_dbfs(s3.get_object(Bucket=bucket, Key=key)["Body"].read())
            if levels is not None:
                s["both_audible"].append(levels[0] > AUDIBLE_DBFS and levels[1] > AUDIBLE_DBFS)
    out: dict[str, dict[str, Any]] = {}
    for step, s in sorted(steps.items()):
        out[str(step)] = {
            "recordings_present": f"{sum(s['present'])}/{len(s['present'])}",
            # Below 1.0 means less audio than call time: the recorder starts at the first audio, so ~0.9 is normal.
            "size_vs_duration": {"p5": pct(s["size_ratio"], 0.05), "p50": pct(s["size_ratio"], 0.5)},
            "both_channels_audible": f"{sum(s['both_audible'])}/{len(s['both_audible'])}"
            if s["both_audible"]
            else None,
        }
    return out


def verify(
    out: Path,
    aut_records: Path | None,
    s3_bucket: str | None,
    *,
    org: str = "org-loadlab",
    project: str = "proj-loadlab",
    audible_sample: int = 10,
    s3_endpoint: str | None = None,
) -> dict[str, Any]:
    rows = latest_rows(out / "calls.jsonl")
    result: dict[str, Any] = {"calls": len(rows)}
    if aut_records is not None:
        result["aut"] = aut_stats(rows, load_jsonl(aut_records))
    if s3_bucket:
        result["s3"] = s3_stats(rows, s3_bucket, org, project, audible_sample, s3_endpoint)
    (out / "verify.json").write_text(json.dumps(result, indent=2))
    return result
