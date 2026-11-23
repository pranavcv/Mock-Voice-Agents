"""Prometheus exporter for whole systems under test: CPU and memory per cgroup slice, and per container in it.

The isolated environment puts each system in a systemd slice of its own (`cgroup_parent` in
deploy/isolated/compose.yml): the single service in `loadlabsingle.slice`, the three services together in
`loadlabthree.slice`. A slice's cgroup holds the sum of everything in it, so the system's total CPU and memory are
read straight from it, against the limits `scripts/isolated.sh` sets on it (memory.max) and on its containers (cpuset).
cAdvisor would be the usual tool, but no release reads Docker 29's containerd image store.

Metrics (read at scrape time, nothing kept):
  loadlab_group_cpu_seconds_total{group}           CPU time of the whole system (rate() = logical CPUs busy)
  loadlab_group_cpus{group}                        logical CPUs it may use (its containers' cpuset)
  loadlab_group_memory_bytes{group}                memory in use (memory.current: anon + page cache)
  loadlab_group_memory_limit_bytes{group}          memory.max of the slice (absent when unlimited)
  loadlab_group_oom_kills_total{group}             processes killed for memory in the slice
  loadlab_group_cpu_pressure_seconds_total{group}  time some task waited for CPU (PSI "some")
  loadlab_container_cpu_seconds_total{group,container}, loadlab_container_memory_bytes{group,container}
"""

from __future__ import annotations

import http.client
import json
import logging
import socket
import time
from collections.abc import Callable, Iterator
from pathlib import Path

from prometheus_client import start_http_server
from prometheus_client.core import REGISTRY, CounterMetricFamily, GaugeMetricFamily
from prometheus_client.registry import Collector

log = logging.getLogger("loadlab.cgroups")


class _UnixHTTPConnection(http.client.HTTPConnection):
    def __init__(self, path: str) -> None:
        super().__init__("localhost", timeout=2)
        self._path = path

    def connect(self) -> None:
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(2)
        self.sock.connect(self._path)


class ContainerNames:
    """Container id -> compose service name, from the Docker API (cached; ids never change names)."""

    def __init__(self, socket_path: str | None) -> None:
        self._socket = socket_path
        self._names: dict[str, str] = {}

    def __call__(self, cid: str) -> str:
        if cid in self._names:
            return self._names[cid]
        name = cid[:12]
        if self._socket:
            try:
                conn = _UnixHTTPConnection(self._socket)
                conn.request("GET", f"/containers/{cid}/json")
                body = json.loads(conn.getresponse().read())
                labels = body.get("Config", {}).get("Labels") or {}
                name = labels.get("com.docker.compose.service") or body.get("Name", "").lstrip("/") or name
            except (OSError, ValueError, http.client.HTTPException) as exc:
                log.debug("no name for %s: %s", cid[:12], exc)
                return name  # not cached: try again next scrape
        self._names[cid] = name
        return name


def _kv(path: Path) -> dict[str, int]:
    out: dict[str, int] = {}
    for line in path.read_text().splitlines():
        key, _, value = line.partition(" ")
        if value.strip().lstrip("-").isdigit():
            out[key] = int(value)
    return out


def _psi_some_total_usec(path: Path) -> int:
    for line in path.read_text().splitlines():
        if line.startswith("some "):
            return int(line.rsplit("total=", 1)[1])
    return 0


def count_cpus(cpuset: str) -> int:
    """'0-1,6-7' -> 4."""
    total = 0
    for part in cpuset.strip().split(","):
        if not part:
            continue
        lo, _, hi = part.partition("-")
        total += int(hi or lo) - int(lo) + 1
    return total


def _cpus_of(slice_dir: Path) -> set[int]:
    cpus: set[int] = set()
    for scope in slice_dir.glob("docker-*.scope"):
        try:
            text = (scope / "cpuset.cpus.effective").read_text().strip()
        except OSError:
            continue
        for part in text.split(","):
            if part:
                lo, _, hi = part.partition("-")
                cpus.update(range(int(lo), int(hi or lo) + 1))
    return cpus


class SliceCollector(Collector):
    def __init__(self, root: Path, groups: dict[str, str], names: Callable[[str], str]) -> None:
        self._root = root
        self._groups = groups
        self._names = names

    def collect(self) -> Iterator[CounterMetricFamily | GaugeMetricFamily]:
        g_cpu = CounterMetricFamily(
            "loadlab_group_cpu_seconds", "CPU time of the whole system", labels=["group"]
        )
        g_cpus = GaugeMetricFamily("loadlab_group_cpus", "Logical CPUs the system may use", labels=["group"])
        g_mem = GaugeMetricFamily(
            "loadlab_group_memory_bytes", "Memory in use by the system", labels=["group"]
        )
        g_lim = GaugeMetricFamily(
            "loadlab_group_memory_limit_bytes", "Memory limit of the system", labels=["group"]
        )
        g_oom = CounterMetricFamily(
            "loadlab_group_oom_kills", "Processes killed for memory", labels=["group"]
        )
        g_psi = CounterMetricFamily(
            "loadlab_group_cpu_pressure_seconds", "Time some task waited for CPU", labels=["group"]
        )
        c_cpu = CounterMetricFamily(
            "loadlab_container_cpu_seconds", "CPU time per container", labels=["group", "container"]
        )
        c_mem = GaugeMetricFamily(
            "loadlab_container_memory_bytes", "Memory in use per container", labels=["group", "container"]
        )
        for group, slice_name in self._groups.items():
            d = self._root / slice_name
            if not d.is_dir():
                continue  # that system is not up
            try:
                g_cpu.add_metric([group], _kv(d / "cpu.stat")["usage_usec"] / 1e6)
                g_mem.add_metric([group], int((d / "memory.current").read_text()))
                limit = (d / "memory.max").read_text().strip()
                if limit != "max":
                    g_lim.add_metric([group], int(limit))
                g_oom.add_metric([group], _kv(d / "memory.events").get("oom_kill", 0))
                g_psi.add_metric([group], _psi_some_total_usec(d / "cpu.pressure") / 1e6)
                cpus = _cpus_of(d)
                if cpus:
                    g_cpus.add_metric([group], len(cpus))
            except (OSError, KeyError, ValueError) as exc:
                log.debug("slice %s unreadable: %s", slice_name, exc)
                continue
            for scope in d.glob("docker-*.scope"):
                cid = scope.name.removeprefix("docker-").removesuffix(".scope")
                try:
                    usage = _kv(scope / "cpu.stat")["usage_usec"] / 1e6
                    mem = int((scope / "memory.current").read_text())
                except (OSError, KeyError, ValueError):
                    continue  # the container just went away
                name = self._names(cid)
                c_cpu.add_metric([group, name], usage)
                c_mem.add_metric([group, name], mem)
        yield from (g_cpu, g_cpus, g_mem, g_lim, g_oom, g_psi, c_cpu, c_mem)


def serve(port: int, groups: dict[str, str], root: Path, docker_socket: str | None) -> None:
    REGISTRY.register(SliceCollector(root, groups, ContainerNames(docker_socket)))
    start_http_server(port)
    log.info("serving cgroup metrics for %s on :%s", ", ".join(f"{g}={s}" for g, s in groups.items()), port)
    while True:
        time.sleep(3600)
