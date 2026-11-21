from __future__ import annotations

import json
from pathlib import Path

from loadlab.resources import in_flight, summarize


def _write(path: Path, rows: list[dict[str, object]]) -> None:
    path.write_text("".join(json.dumps(r) + "\n" for r in rows))


def test_summary_groups_by_calls_in_flight_and_fits_the_marginal_cost(tmp_path: Path) -> None:
    calls = [
        {"launched_at": 10.0, "finished_at": 30.0, "outcome": "report"},
        {"launched_at": 20.0, "finished_at": 30.0, "outcome": "report"},
        {"launched_at": 21.0, "finished_at": 22.0, "outcome": "rejected"},  # never ran: not in flight
    ]
    _write(tmp_path / "calls.jsonl", calls)

    def svc(cores: float, ws: float) -> dict[str, float]:
        return {"cores": cores, "cpu_pressure": 0.0, "ws_mib": ws, "anon_mib": ws, "mem_mib": ws, "pids": 3}

    # 0 calls: 1.0 core, 1000 MiB; 1 call: +0.5 core, +200 MiB; 2 calls: +1.0, +400. The mock is not SUT.
    samples = [
        {"ts": 5.0, "nva": svc(0.6, 600), "bridge": svc(0.4, 400), "mock-aut": svc(0.1, 300)},
        {"ts": 15.0, "nva": svc(0.9, 720), "bridge": svc(0.6, 480), "mock-aut": svc(0.1, 300)},
        {"ts": 25.0, "nva": svc(1.2, 840), "bridge": svc(0.8, 560), "mock-aut": svc(0.2, 300)},
    ]
    _write(tmp_path / "resources.jsonl", samples)

    assert in_flight(calls, 21.5) == 2
    result = summarize(tmp_path, ["nva", "bridge", "recorder"])
    levels = result["by_calls_in_flight"]
    assert set(levels) == {"0", "1", "2"}
    assert levels["0"]["sut_total"] == {"cores": 1.0, "ws_mib": 1000.0}
    assert levels["2"]["sut_total"] == {"cores": 2.0, "ws_mib": 1400.0}
    assert result["marginal"] == {"cores_per_call": 0.5, "mib_per_call": 200.0}
    assert (tmp_path / "resources.json").exists()


def test_ui_runs_take_calls_in_flight_from_the_mock_records(tmp_path: Path) -> None:
    from loadlab.resources import load_calls

    _write(tmp_path / "aut-calls.jsonl", [{"started_at": 1.0, "ended_at": 9.0, "session_id": "s"}])
    calls = load_calls(tmp_path)
    assert calls == [{"launched_at": 1.0, "finished_at": 9.0, "outcome": "aut"}]
    assert in_flight(calls, 5.0) == 1 and in_flight(calls, 10.0) == 0
