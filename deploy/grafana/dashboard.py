"""Generate deploy/grafana/dashboards/voice-load.json. Edit the panels here, then: python deploy/grafana/dashboard.py

Container metrics come from cAdvisor. Its label for "which service" differs by platform, so the dashboard has a
`group` variable: `container_label_com_docker_compose_service` on docker compose nodes, `container` on Kubernetes.
Metric names to confirm on the first run (they depend on versions): livekit-server's `livekit_*`.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

DS = {"type": "prometheus", "uid": "loadlab-prom"}
SVC = '$group=~"netra-.*"'
CALLS = "clamp_min(sum(loadlab_aut_active_calls), 1)"

_id = 0


def _next_id() -> int:
    global _id
    _id += 1
    return _id


def row(title: str, y: int) -> dict[str, Any]:
    return {
        "type": "row",
        "title": title,
        "id": _next_id(),
        "collapsed": False,
        "gridPos": {"h": 1, "w": 24, "x": 0, "y": y},
    }


def ts(
    title: str,
    targets: list[tuple[str, str]],
    x: int,
    y: int,
    *,
    unit: str = "short",
    w: int = 8,
    h: int = 8,
    description: str = "",
    threshold: float | None = None,
) -> dict[str, Any]:
    panel: dict[str, Any] = {
        "type": "timeseries",
        "id": _next_id(),
        "title": title,
        "description": description,
        "datasource": DS,
        "gridPos": {"h": h, "w": w, "x": x, "y": y},
        "fieldConfig": {
            "defaults": {"unit": unit, "custom": {"lineWidth": 2, "fillOpacity": 5}},
            "overrides": [],
        },
        "options": {"legend": {"displayMode": "list", "placement": "bottom"}, "tooltip": {"mode": "multi"}},
        "targets": [
            {"datasource": DS, "refId": chr(65 + i), "expr": expr, "legendFormat": legend}
            for i, (expr, legend) in enumerate(targets)
        ],
    }
    if threshold is not None:
        panel["fieldConfig"]["defaults"]["thresholds"] = {
            "mode": "absolute",
            "steps": [{"color": "green", "value": None}, {"color": "red", "value": threshold}],
        }
        panel["fieldConfig"]["defaults"]["custom"]["thresholdsStyle"] = {"mode": "line"}
    return panel


def build() -> dict[str, Any]:
    panels: list[dict[str, Any]] = []
    y = 0
    panels.append(row("Load", y))
    y += 1
    panels += [
        ts(
            "Concurrent calls",
            [
                ("sum(loadlab_aut_active_calls)", "mock AUT open calls"),
                ("sum by (service) (lk_agents_active_job_count)", "{{service}} jobs"),
            ],
            0,
            y,
            description="Calls the mock AUT has open, and jobs each worker is running.",
        ),
        ts(
            "Worker load (admission stops at 0.7)",
            [("lk_agents_worker_load", "{{service}} {{instance}}")],
            8,
            y,
            unit="percentunit",
            threshold=0.7,
            description="livekit-agents' CPU moving average. Above 0.7 a worker refuses new jobs (production mode).",
        ),
        ts(
            "Job process start time p95",
            [
                (
                    "histogram_quantile(0.95, sum by (le, service) (rate(lk_agents_proc_initialize_duration_seconds_bucket[5m])))",
                    "{{service}}",
                ),
                ("lk_agents_child_process_count", "{{service}} processes"),
            ],
            16,
            y,
            unit="s",
            description="Cold starts when NUM_IDLE_PROCESSES warm processes run out.",
        ),
    ]
    y += 8
    panels.append(row("Resources per service (cAdvisor)", y))
    y += 1
    panels += [
        ts(
            "CPU (cores)",
            [(f"sum by ($group) (rate(container_cpu_usage_seconds_total{{{SVC}}}[1m]))", "{{$group}}")],
            0,
            y,
        ),
        ts(
            "Memory (working set)",
            [(f"sum by ($group) (container_memory_working_set_bytes{{{SVC}}})", "{{$group}}")],
            8,
            y,
            unit="bytes",
        ),
        ts(
            "Network (bytes/s)",
            [
                (
                    f"sum by ($group) (rate(container_network_receive_bytes_total{{{SVC}}}[1m]))",
                    "{{$group}} rx",
                ),
                (
                    f"sum by ($group) (rate(container_network_transmit_bytes_total{{{SVC}}}[1m]))",
                    "{{$group}} tx",
                ),
            ],
            16,
            y,
            unit="Bps",
        ),
        ts(
            "CPU per concurrent call (cores)",
            [
                (
                    f"sum by ($group) (rate(container_cpu_usage_seconds_total{{{SVC}}}[1m])) / scalar({CALLS})",
                    "{{$group}}",
                )
            ],
            0,
            y + 8,
            description="Includes each worker's idle baseline: read the slope across steps, not one value.",
        ),
        ts(
            "Memory per concurrent call",
            [
                (
                    f"sum by ($group) (container_memory_working_set_bytes{{{SVC}}}) / scalar({CALLS})",
                    "{{$group}}",
                )
            ],
            8,
            y + 8,
            unit="bytes",
        ),
        ts(
            "CPU throttling",
            [
                (
                    f"sum by ($group) (rate(container_cpu_cfs_throttled_seconds_total{{{SVC}}}[1m]))",
                    "{{$group}}",
                )
            ],
            16,
            y + 8,
            unit="s",
            description="Non-zero means the CPU limit is binding: audio timing will suffer.",
        ),
    ]
    y += 16
    panels.append(row("Call quality, seen from the agent's side (mock AUT)", y))
    y += 1
    panels += [
        ts(
            "Persona response time",
            [
                (
                    "histogram_quantile(0.5, sum by (le) (rate(loadlab_aut_persona_response_seconds_bucket[2m])))",
                    "p50",
                ),
                (
                    "histogram_quantile(0.95, sum by (le) (rate(loadlab_aut_persona_response_seconds_bucket[2m])))",
                    "p95",
                ),
            ],
            0,
            y,
            unit="s",
            description="End of the agent's speech to start of the persona's reply, as heard on the uplink. Includes nva's "
            "endpointing delay (default 2 s): watch how it moves with load.",
        ),
        ts(
            "Uplink audio continuity",
            [
                ("rate(loadlab_aut_uplink_gaps_over_100ms_total[1m])", "gaps > 100 ms /s"),
                (
                    "histogram_quantile(0.99, sum by (le) (rate(loadlab_aut_uplink_interarrival_seconds_bucket[1m])))",
                    "frame interval p99",
                ),
            ],
            8,
            y,
            description="Frames from the bridge (nva's audio). Gaps mean nva or the bridge starved.",
        ),
        ts(
            "Calls ending, by cause (per min)",
            [
                ("sum by (end) (rate(loadlab_aut_calls_total[1m])) * 60", "{{end}}"),
                ('sum(rate(loadlab_aut_handshakes_total{result!="ok"}[1m])) * 60', "handshakes refused"),
            ],
            16,
            y,
        ),
        ts(
            "Turns and interruptions (per min)",
            [
                ("rate(loadlab_aut_bot_turns_total[1m]) * 60", "agent turns"),
                ("rate(loadlab_aut_interruptions_total[1m]) * 60", "barge-ins"),
                ("rate(loadlab_aut_reprompts_total[1m]) * 60", "reprompts (persona silent)"),
            ],
            0,
            y + 8,
        ),
        ts(
            "Events sent to the bridge (per s)",
            [("sum by (type) (rate(loadlab_aut_events_sent_total[1m]))", "{{type}}")],
            8,
            y + 8,
        ),
        ts(
            "end_call from the fake LLM (per min)",
            [("sum by (goal) (rate(loadlab_provider_end_call_tool_calls_total[1m])) * 60", "{{goal}}")],
            16,
            y + 8,
        ),
    ]
    y += 16
    panels.append(row("Fake providers", y))
    y += 1
    panels += [
        ts(
            "Requests (per s)",
            [
                (
                    "sum by (endpoint, status) (rate(loadlab_provider_requests_total[1m]))",
                    "{{endpoint}} {{status}}",
                )
            ],
            0,
            y,
        ),
        ts(
            "Response time p95",
            [
                (
                    "histogram_quantile(0.95, sum by (le, endpoint) (rate(loadlab_provider_response_seconds_bucket[2m])))",
                    "{{endpoint}}",
                )
            ],
            8,
            y,
            unit="s",
        ),
        ts("In flight", [("sum by (endpoint) (loadlab_provider_inflight)", "{{endpoint}}")], 16, y),
    ]
    y += 8
    panels.append(row("Mock health (must stay flat, or the result measures the mocks)", y))
    y += 1
    panels += [
        ts(
            "Event-loop lag p99",
            [
                (
                    "histogram_quantile(0.99, sum by (le, component) (rate(loadlab_loop_lag_seconds_bucket[1m])))",
                    "{{component}}",
                )
            ],
            0,
            y,
            unit="s",
            threshold=0.02,
        ),
        ts(
            "Downlink frames sent after playout time (per s)",
            [
                (
                    'rate(loadlab_aut_pacer_lateness_seconds_count[1m]) - ignoring(le) rate(loadlab_aut_pacer_lateness_seconds_bucket{le="0.001"}[1m])',
                    "late frames /s",
                )
            ],
            8,
            y,
        ),
        ts(
            "Mock CPU (cores)",
            [
                (
                    'sum by (job, instance) (rate(process_cpu_seconds_total{job=~"mock-aut|fake-openai"}[1m]))',
                    "{{job}} {{instance}}",
                )
            ],
            16,
            y,
            threshold=0.8,
        ),
    ]
    y += 8
    panels.append(row("LiveKit server", y))
    y += 1
    panels += [
        ts(
            "Rooms and participants",
            [("sum(livekit_room_total)", "rooms"), ("sum(livekit_participant_total)", "participants")],
            0,
            y,
        ),
        ts("Packet loss", [("sum by (type) (rate(livekit_packet_loss_total[1m]))", "{{type}}")], 8, y),
        ts(
            "Host CPU (node-exporter)",
            [('1 - avg by (node) (rate(node_cpu_seconds_total{mode="idle"}[1m]))', "{{node}}")],
            16,
            y,
            unit="percentunit",
        ),
    ]
    return {
        "uid": "loadlab-voice",
        "title": "Voice load test",
        "tags": ["loadlab"],
        "timezone": "browser",
        "schemaVersion": 39,
        "refresh": "10s",
        "time": {"from": "now-1h", "to": "now"},
        "annotations": {
            "list": [
                {
                    "name": "Load steps",
                    "datasource": {"type": "grafana", "uid": "-- Grafana --"},
                    "enable": True,
                    "iconColor": "orange",
                    "target": {"type": "tags", "tags": ["loadlab"], "limit": 500, "matchAny": True},
                }
            ]
        },
        "templating": {
            "list": [
                {
                    "name": "group",
                    "label": "Service label",
                    "type": "custom",
                    "query": "container_label_com_docker_compose_service,container",
                    "current": {
                        "text": "container_label_com_docker_compose_service",
                        "value": "container_label_com_docker_compose_service",
                    },
                    "options": [],
                }
            ]
        },
        "panels": panels,
    }


if __name__ == "__main__":
    out = Path(__file__).parent / "dashboards" / "voice-load.json"
    out.write_text(json.dumps(build(), indent=1) + "\n")
    print(f"wrote {out}")
