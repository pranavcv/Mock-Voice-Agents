"""The exporter reads each system's slice (its total) and the containers in it, from a cgroup v2 tree."""

from pathlib import Path

from loadlab.cgroup_exporter import ContainerNames, SliceCollector, count_cpus


def _cg(d: Path, *, usec: int, mem: int, cpuset: str | None = None, limit: str | None = None) -> None:
    d.mkdir(parents=True)
    (d / "cpu.stat").write_text(f"usage_usec {usec}\nuser_usec 1\n")
    (d / "memory.current").write_text(f"{mem}\n")
    (d / "memory.events").write_text("low 0\nhigh 0\nmax 3\noom 1\noom_kill 1\n")
    (d / "cpu.pressure").write_text("some avg10=0.00 avg60=0.00 avg300=0.00 total=2500000\n")
    if limit is not None:
        (d / "memory.max").write_text(f"{limit}\n")
    if cpuset is not None:
        (d / "cpuset.cpus.effective").write_text(f"{cpuset}\n")


def _samples(collector: SliceCollector) -> dict[tuple[str, tuple[str, ...]], float]:
    out = {}
    for family in collector.collect():
        for s in family.samples:
            out[(s.name, tuple(s.labels.values()))] = s.value
    return out


def test_count_cpus():
    assert count_cpus("0-1,6-7") == 4
    assert count_cpus("2") == 1
    assert count_cpus("") == 0


def test_a_slice_is_the_system_total_and_its_containers_are_broken_out(tmp_path: Path):
    three = tmp_path / "loadlabthree.slice"
    _cg(three, usec=9_000_000, mem=3 * 2**30 - 1, limit=str(3 * 2**30))
    _cg(three / "docker-aaa.scope", usec=5_000_000, mem=2**30, cpuset="2-3,8-9")
    _cg(three / "docker-bbb.scope", usec=4_000_000, mem=2**29, cpuset="2-3,8-9")
    names = {"aaa": "nva", "bbb": "bridge"}
    collector = SliceCollector(
        tmp_path, {"three": "loadlabthree.slice", "single": "loadlabsingle.slice"}, lambda cid: names[cid]
    )

    s = _samples(collector)

    assert s[("loadlab_group_cpu_seconds_total", ("three",))] == 9.0
    assert s[("loadlab_group_memory_bytes", ("three",))] == 3 * 2**30 - 1
    assert s[("loadlab_group_memory_limit_bytes", ("three",))] == 3 * 2**30
    assert s[("loadlab_group_cpus", ("three",))] == 4
    assert s[("loadlab_group_oom_kills_total", ("three",))] == 1
    assert s[("loadlab_group_cpu_pressure_seconds_total", ("three",))] == 2.5
    assert s[("loadlab_container_cpu_seconds_total", ("three", "nva"))] == 5.0
    assert s[("loadlab_container_memory_bytes", ("three", "bridge"))] == 2**29
    # A system that is not up has no slice, and no series.
    assert not any(labels and labels[0] == "single" for _, labels in s)


def test_an_unlimited_slice_has_no_limit_series(tmp_path: Path):
    _cg(tmp_path / "loadlabsingle.slice", usec=1, mem=1, limit="max")

    s = _samples(SliceCollector(tmp_path, {"single": "loadlabsingle.slice"}, ContainerNames(None)))

    assert ("loadlab_group_memory_limit_bytes", ("single",)) not in s


def test_names_without_docker_fall_back_to_the_short_id():
    assert ContainerNames(None)("0123456789abcdef") == "0123456789ab"
