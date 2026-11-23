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


# --- "Systems: CPU and memory": each system under test as a whole (its slice), from `loadlab cgroups` ---------------

CPU_PCT = "100 * rate(loadlab_group_cpu_seconds_total[15s]) / on (group) loadlab_group_cpus"
NAMES = {"single": "single service", "three": "three services"}


def cpu_pct(group: str) -> str:
    sel = f'{{group="{group}"}}'
    return f"100 * rate(loadlab_group_cpu_seconds_total{sel}[15s]) / on (group) loadlab_group_cpus{sel}"


def stat(
    title: str, expr: str, x: int, y: int, *, unit: str, w: int = 4, red: float | None = None
) -> dict[str, Any]:
    steps: list[dict[str, Any]] = [{"color": "green", "value": None}]
    if red is not None:
        steps += [{"color": "orange", "value": red * 0.85}, {"color": "red", "value": red}]
    return {
        "type": "stat",
        "id": _next_id(),
        "title": title,
        "datasource": DS,
        "gridPos": {"h": 4, "w": w, "x": x, "y": y},
        "fieldConfig": {
            "defaults": {"unit": unit, "thresholds": {"mode": "absolute", "steps": steps}},
            "overrides": [],
        },
        "options": {
            "reduceOptions": {"calcs": ["lastNotNull"]},
            "colorMode": "background",
            "graphMode": "area",
        },
        "targets": [{"datasource": DS, "refId": "A", "expr": expr, "legendFormat": "__auto"}],
    }


def build_systems() -> dict[str, Any]:
    panels: list[dict[str, Any]] = []
    y = 0
    panels.append(row("Now (each system: 2 cores, 3 GiB in the pair layout)", y))
    y += 1
    x = 0
    for g in ("single", "three"):
        panels += [
            stat(f"{NAMES[g]}: CPU", cpu_pct(g), x, y, unit="percent", red=70),
            stat(f"{NAMES[g]}: memory", f'loadlab_group_memory_bytes{{group="{g}"}}', x + 4, y, unit="bytes"),
            stat(
                f"{NAMES[g]}: memory %",
                f'100 * loadlab_group_memory_bytes{{group="{g}"}} / loadlab_group_memory_limit_bytes{{group="{g}"}}',
                x + 8,
                y,
                unit="percent",
                red=90,
            ),
        ]
        x += 12
    y += 4
    panels += [
        stat("Calls in flight (mock agent)", "sum(loadlab_aut_active_calls)", 0, y, unit="short", w=6),
        stat(
            "Single service: calls in its processes",
            "sum(nva_single_calls_in_flight)",
            6,
            y,
            unit="short",
            w=6,
        ),
        stat(
            "Out-of-memory kills, single (this range)",
            'increase(loadlab_group_oom_kills_total{group="single"}[$__range])',
            12,
            y,
            unit="short",
            w=6,
            red=1,
        ),
        stat(
            "Out-of-memory kills, three (this range)",
            'increase(loadlab_group_oom_kills_total{group="three"}[$__range])',
            18,
            y,
            unit="short",
            w=6,
            red=1,
        ),
    ]
    y += 4
    panels.append(row("Whole system over time", y))
    y += 1
    panels += [
        ts(
            "CPU used, % of the system's CPUs",
            [(CPU_PCT, "{{group}}")],
            0,
            y,
            unit="percent",
            w=12,
            h=9,
            threshold=70,
            description="100% = every CPU the system may use is busy (2 cores = 4 threads in the pair layout). In the "
            "load test the audio stayed clean up to about 70%.",
        ),
        ts(
            "Memory used vs limit",
            [
                ("loadlab_group_memory_bytes", "{{group}} used"),
                ("loadlab_group_memory_limit_bytes", "{{group}} limit"),
            ],
            12,
            y,
            unit="bytes",
            w=12,
            h=9,
            description="memory.current of the system's slice (all its containers) against the slice's memory.max. At "
            "the limit the kernel reclaims cache first, then kills a process (see out-of-memory kills).",
        ),
    ]
    y += 9
    panels += [
        ts(
            "CPU in logical CPUs (cores x threads)",
            [
                ("rate(loadlab_group_cpu_seconds_total[15s])", "{{group}} used"),
                ("loadlab_group_cpus", "{{group}} available"),
            ],
            0,
            y,
            w=12,
            description="1.0 = one logical CPU fully busy. Two cores with hyper-threading are 4 logical CPUs.",
        ),
        ts(
            "CPU pressure (time something waited for CPU)",
            [("rate(loadlab_group_cpu_pressure_seconds_total[15s])", "{{group}}")],
            12,
            y,
            unit="percentunit",
            w=12,
            description="Share of time at least one task in the system was runnable but waiting. Rising pressure is "
            "the first sign of starved audio.",
        ),
    ]
    y += 8
    panels.append(row("Per container", y))
    y += 1
    panels += [
        ts(
            "CPU per container (logical CPUs)",
            [("rate(loadlab_container_cpu_seconds_total[15s])", "{{group}} / {{container}}")],
            0,
            y,
            w=12,
        ),
        ts(
            "Memory per container",
            [("loadlab_container_memory_bytes", "{{group}} / {{container}}")],
            12,
            y,
            unit="bytes",
            w=12,
        ),
    ]
    return {
        "uid": "loadlab-systems",
        "title": "Systems: CPU and memory",
        "tags": ["loadlab"],
        "timezone": "browser",
        "schemaVersion": 39,
        "refresh": "5s",
        "time": {"from": "now-30m", "to": "now"},
        "panels": panels,
    }


if __name__ == "__main__":
    out = Path(__file__).parent / "dashboards" / "voice-load.json"
    out.write_text(json.dumps(build(), indent=1) + "\n")
    print(f"wrote {out}")
    out = Path(__file__).parent / "dashboards" / "systems.json"
    out.write_text(json.dumps(build_systems(), indent=1) + "\n")
    print(f"wrote {out}")
