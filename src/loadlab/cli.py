"""`loadlab <command>`: run `loadlab <command> --help` for each command's options."""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
from pathlib import Path

from loadlab.runtime import new_loop


def _env(name: str) -> str:
    value = os.environ.get(name)
    if not value:
        raise SystemExit(f"{name} is not set")
    return value


def cmd_aut(a: argparse.Namespace) -> None:
    from loadlab.aut.server import serve

    serve(a.corpus, a.profiles, a.host, a.port, a.records, a.save_audio)


def cmd_providers(a: argparse.Namespace) -> None:
    from loadlab.providers.server import serve

    serve(a.corpus, a.profiles, a.host, a.port)


def cmd_corpus(a: argparse.Namespace) -> None:
    from loadlab import corpus_build as cb

    if a.source == "synthetic":
        refs = cb.synthetic()
    elif a.input is None:
        raise SystemExit("--input is required for this source")
    elif a.source == "dailytalk":
        refs = cb.dailytalk(a.input)
    elif a.source == "librispeech":
        refs = cb.librispeech(a.input)
    else:
        refs = cb.generic(a.input)
    counts = cb.build(
        refs,
        a.out,
        source=a.source,
        aut_speakers=set(a.aut_speaker) if a.aut_speaker else None,
        max_per_role=a.max_per_role,
        seed=a.seed,
    )
    print(json.dumps(counts, indent=2, sort_keys=True))


def cmd_drive(a: argparse.Namespace) -> None:
    from loadlab.driver.backend import CallSpec, default_nva, with_overrides
    from loadlab.driver.run import DriveConfig, Driver, parse_schedule

    loaded = json.loads(a.nva_config.read_text()) if a.nva_config else default_nva(a.provider_url)
    # A list is several call configs (e.g. a dataset's scenarios), used in turn.
    configs = loaded if isinstance(loaded, list) else [loaded]
    configs = [with_overrides(c, max_duration_s=a.max_duration, max_turns=a.max_turns) for c in configs]
    nva = configs[0]
    schedule = parse_schedule(a.steps, a.hold, a.spike)
    launch_rate = a.spike / a.spike_window if a.spike else a.launch_rate
    cfg = DriveConfig(
        spec=CallSpec(aut_url=a.aut_url, nva=nva, aut_token=os.environ.get("LOADLAB_AUT_TOKEN") or None),
        schedule=schedule,
        out=a.out,
        launch_rate=launch_rate,
        call_timeout_s=a.call_timeout,
        drain=not a.no_drain,
        sink_host=a.sink_host,
        sink_port=a.sink_port,
        grafana_url=a.grafana_url,
        label=a.label,
        system=a.system,
        max_calls=a.max_calls,
        variants=configs if len(configs) > 1 else None,
        worker_url=a.worker_url,
        callback_base=a.callback_base or f"http://host.docker.internal:{a.sink_port}",
    )
    multi = a.system == "multi"
    driver = Driver(
        cfg,
        _env("LIVEKIT_URL") if multi else None,
        _env("LIVEKIT_API_KEY") if multi else os.environ.get("LIVEKIT_API_KEY"),
        _env("LIVEKIT_API_SECRET") if multi else os.environ.get("LIVEKIT_API_SECRET"),
        os.environ.get("REDIS_URL", "redis://localhost:6379"),
        _env("COMMON_ENCRYPTION_KEY"),
    )
    loop = new_loop()
    try:
        summary = loop.run_until_complete(driver.run())
    finally:
        loop.close()
    print(json.dumps(summary["overall"], indent=2))


def cmd_sink(a: argparse.Namespace) -> None:
    from aiohttp import web

    from loadlab.driver.sink import Sink, build_app

    sink = Sink(
        a.out, lk_key=os.environ.get("LIVEKIT_API_KEY"), lk_secret=os.environ.get("LIVEKIT_API_SECRET")
    )
    web.run_app(build_app(sink), host=a.host, port=a.port, print=None, access_log=None)


def cmd_verify(a: argparse.Namespace) -> None:
    from loadlab.driver.verify import verify

    result = verify(
        a.out,
        a.aut_records,
        a.s3_bucket,
        org=a.org,
        project=a.project,
        audible_sample=a.audible_sample,
        s3_endpoint=os.environ.get("S3_ENDPOINT_URL"),
    )
    print(json.dumps(result, indent=2))


def cmd_bench(a: argparse.Namespace) -> None:
    from loadlab.bench import bench
    from loadlab.corpus import Corpus, Role, pcm_key

    corpus = Corpus.load(a.corpus, {Role.PERSONA: [pcm_key(16000)]})
    loop = new_loop()
    try:
        result = loop.run_until_complete(bench(a.url, corpus, a.connections, a.seconds, a.ramp))
    finally:
        loop.close()
    print(json.dumps(result.__dict__, indent=2))


def cmd_resources(a: argparse.Namespace) -> None:
    from loadlab import resources

    if a.action == "sample":
        if a.file is None:
            raise SystemExit("sample needs --file")
        hosts = {name: int(pgid) for name, _, pgid in (h.partition("=") for h in a.host or [])}
        resources.sample(a.project, a.file, a.interval, hosts=hosts)
    else:
        if a.out is None:
            raise SystemExit("summarize needs --out")
        print(json.dumps(resources.summarize(a.out, a.sut.split(",")), indent=2))


def cmd_cgroups(a: argparse.Namespace) -> None:
    from loadlab import cgroup_exporter

    groups = dict(g.partition("=")[::2] for g in a.group)
    cgroup_exporter.serve(a.port, groups, a.root, a.docker_socket or None)


def cmd_audio(a: argparse.Namespace) -> None:
    from loadlab.audio_check import analyze

    result = analyze(a.dir, a.buffer_ms / 1000.0, write_wav=not a.no_wav)
    print(json.dumps(result["summary"], indent=2))


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="loadlab", description=__doc__)
    sub = p.add_subparsers(dest="command", required=True)

    s = sub.add_parser("aut", help="mock agent under test (custom websocket)")
    s.add_argument("--corpus", type=Path, default=Path("corpus-data"))
    s.add_argument("--profiles", type=Path, default=Path("profiles/aut.yaml"))
    s.add_argument("--host", default="0.0.0.0")
    s.add_argument("--port", type=int, default=8765)
    s.add_argument("--records", type=Path, default=Path("out/aut-calls.jsonl"), help="one JSON line per call")
    s.add_argument(
        "--save-audio",
        type=Path,
        default=Path(os.environ["LOADLAB_SAVE_AUDIO"]) if os.environ.get("LOADLAB_SAVE_AUDIO") else None,
        help="save the persona audio each call receives, with arrival times, here (env LOADLAB_SAVE_AUDIO)",
    )
    s.set_defaults(func=cmd_aut)

    s = sub.add_parser("providers", help="fake OpenAI-compatible STT / LLM / TTS")
    s.add_argument("--corpus", type=Path, default=Path("corpus-data"))
    s.add_argument("--profiles", type=Path, default=Path("profiles/providers.yaml"))
    s.add_argument("--host", default="0.0.0.0")
    s.add_argument("--port", type=int, default=8766)
    s.set_defaults(func=cmd_providers)

    s = sub.add_parser("corpus", help="build the speech corpus")
    s.add_argument("action", choices=["build"])
    s.add_argument(
        "--source", choices=["dailytalk", "librispeech", "generic", "synthetic"], default="dailytalk"
    )
    s.add_argument("--input", type=Path)
    s.add_argument("--out", type=Path, default=Path("corpus-data"))
    s.add_argument(
        "--aut-speaker", action="append", help="speaker id(s) that voice the AUT (default: alternate)"
    )
    s.add_argument("--max-per-role", type=int, default=800)
    s.add_argument("--seed", type=int, default=1)
    s.set_defaults(func=cmd_corpus)

    s = sub.add_parser("resources", help="per-container CPU / memory from cgroup v2 (sample, summarize)")
    s.add_argument("action", choices=["sample", "summarize"])
    s.add_argument("--project", default="loadlab-iso", help="docker compose project to sample")
    s.add_argument("--file", type=Path, help="sample: JSONL to append to")
    s.add_argument("--interval", type=float, default=2.0)
    s.add_argument(
        "--host", action="append", help="sample a host process group too: NAME=PGID (e.g. backend=12345)"
    )
    s.add_argument("--out", type=Path, help="summarize: a run directory with calls.jsonl and resources.jsonl")
    s.add_argument(
        "--sut", default="nva,bridge,recorder,single", help="services counted as the system under test"
    )
    s.set_defaults(func=cmd_resources)

    s = sub.add_parser(
        "cgroups", help="Prometheus exporter: CPU / memory per system slice and its containers"
    )
    s.add_argument("--port", type=int, default=9105)
    s.add_argument(
        "--group",
        action="append",
        default=[],
        help="NAME=SLICE, e.g. single=loadlabsingle.slice (repeat); the slice's cgroup is read under --root",
    )
    s.add_argument("--root", type=Path, default=Path("/sys/fs/cgroup"))
    s.add_argument("--docker-socket", default="/var/run/docker.sock", help="for container names; '' to skip")
    s.set_defaults(func=cmd_cgroups)

    s = sub.add_parser("audio", help="find dropouts in the persona audio the mock saved (--save-audio)")
    s.add_argument("action", choices=["analyze"])
    s.add_argument("--dir", type=Path, required=True, help="directory with <session>.pcm/.arrivals/.json")
    s.add_argument("--buffer-ms", type=float, default=60.0, help="the simulated listener's playout buffer")
    s.add_argument("--no-wav", action="store_true", help="do not write the playout WAVs")
    s.set_defaults(func=cmd_audio)

    s = sub.add_parser("drive", help="play the backend: start calls in steps of concurrency")
    s.add_argument(
        "--system",
        choices=["multi", "single"],
        default="multi",
        help="multi: three services over LiveKit (needs LIVEKIT_*, REDIS_URL); single: POST /simulations",
    )
    s.add_argument("--worker-url", help="single service base URL, e.g. http://127.0.0.1:18080")
    s.add_argument(
        "--callback-base",
        help="single service: how the worker reaches this driver's sink "
        "(default http://host.docker.internal:<sink-port>)",
    )
    s.add_argument("--aut-url", required=True, help="mock AUT websocket URL, query string included")
    s.add_argument(
        "--provider-url", default="http://127.0.0.1:8766/v1", help="fake providers base URL for nva"
    )
    s.add_argument(
        "--nva-config",
        type=Path,
        help="JSON for the room metadata's `nva` block (replaces the default); a list is used in turn, one per call",
    )
    s.add_argument("--max-calls", type=int, help="stop launching after this many calls, then drain")
    s.add_argument("--steps", help="concurrency targets, e.g. 1,5,10,20")
    s.add_argument("--hold", type=float, default=600.0, help="seconds per step")
    s.add_argument("--spike", type=int, help="go from 0 to N calls within --spike-window")
    s.add_argument("--spike-window", type=float, default=30.0)
    s.add_argument("--launch-rate", type=float, default=2.0, help="max new calls per second")
    s.add_argument("--max-duration", type=int, help="override limits.maxDurationSeconds")
    s.add_argument("--max-turns", type=int, help="override limits.maxTurns")
    s.add_argument(
        "--call-timeout", type=float, default=900.0, help="give up on a call (and delete its room) after"
    )
    s.add_argument(
        "--no-drain", action="store_true", help="do not wait for running calls after the last step"
    )
    s.add_argument("--sink-host", default="0.0.0.0")
    s.add_argument("--sink-port", type=int, default=8090)
    s.add_argument("--grafana-url")
    s.add_argument("--label", default="loadlab")
    s.add_argument("--out", type=Path, required=True)
    s.set_defaults(func=cmd_drive)

    s = sub.add_parser("sink", help="standalone report + webhook sink (debugging)")
    s.add_argument("--host", default="0.0.0.0")
    s.add_argument("--port", type=int, default=8090)
    s.add_argument("--out", type=Path, default=Path("out/sink"))
    s.set_defaults(func=cmd_sink)

    s = sub.add_parser("verify", help="join a drive run with mock AUT records and S3 recordings")
    s.add_argument("--out", type=Path, required=True)
    s.add_argument("--aut-records", type=Path)
    s.add_argument("--s3-bucket")
    s.add_argument("--org", default="org-loadlab")
    s.add_argument("--project", default="proj-loadlab")
    s.add_argument("--audible-sample", type=int, default=10)
    s.set_defaults(func=cmd_verify)

    s = sub.add_parser("bench", help="load-test the mock AUT itself (no LiveKit)")
    s.add_argument("--url", required=True)
    s.add_argument("--corpus", type=Path, default=Path("corpus-data"))
    s.add_argument("--connections", type=int, default=50)
    s.add_argument("--seconds", type=float, default=60.0)
    s.add_argument("--ramp", type=float, default=10.0, help="seconds to open all connections")
    s.set_defaults(func=cmd_bench)
    return p


def main(argv: list[str] | None = None) -> None:
    logging.basicConfig(
        level=os.environ.get("LOG_LEVEL", "INFO"), format="%(asctime)s %(name)s %(levelname)s %(message)s"
    )
    args = build_parser().parse_args(argv)
    args.func(args)


if __name__ == "__main__":
    main(sys.argv[1:])
