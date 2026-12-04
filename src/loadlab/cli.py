"""`loadlab <command>`: run `loadlab <command> --help` for each command's options."""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
from pathlib import Path


def cmd_models(a: argparse.Namespace) -> None:
    from loadlab.models.app import serve

    serve(a.corpus, a.profiles, a.host, a.port)


def cmd_agent(a: argparse.Namespace) -> None:
    from loadlab.agent.server import serve

    serve(a.profiles, a.host, a.port, a.models_url)


def cmd_corpus(a: argparse.Namespace) -> None:
    from loadlab import corpus_build as cb

    if a.source == "synthetic":
        refs = cb.synthetic()
    elif a.input is None:
        raise SystemExit("--input is required for librispeech")
    else:
        refs = cb.librispeech(a.input)
    counts = cb.build(refs, a.out, source=a.source, max_per_role=a.max_per_role, seed=a.seed)
    print(json.dumps(counts, indent=2, sort_keys=True))


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="loadlab", description=__doc__)
    sub = p.add_subparsers(dest="command", required=True)

    s = sub.add_parser("models", help="mock STT / LLM / TTS vendors (OpenAI, Deepgram, Cartesia, Smallest)")
    s.add_argument("--corpus", type=Path, default=Path(os.environ.get("CORPUS_DIR", "corpus-data")))
    s.add_argument("--profiles", type=Path, default=Path("profiles/models.yaml"))
    s.add_argument("--host", default="0.0.0.0")
    s.add_argument("--port", type=int, default=int(os.environ.get("MODELS_PORT", "8766")))
    s.set_defaults(func=cmd_models)

    s = sub.add_parser("agent", help="mock custom (websocket) agent")
    s.add_argument("--profiles", type=Path, default=Path("profiles/agent.yaml"))
    s.add_argument("--host", default="0.0.0.0")
    s.add_argument("--port", type=int, default=int(os.environ.get("AGENT_PORT", "8765")))
    s.add_argument(
        "--models-url",
        default=os.environ.get("MODELS_URL", "http://localhost:8766/openai/v1"),
        help="OpenAI-style base URL of the mock models (env MODELS_URL)",
    )
    s.set_defaults(func=cmd_agent)

    s = sub.add_parser("corpus", help="build the speech corpus")
    s.add_argument("action", choices=["build"])
    s.add_argument("--source", choices=["librispeech", "synthetic"], default="librispeech")
    s.add_argument("--input", type=Path)
    s.add_argument("--out", type=Path, default=Path("corpus-data"))
    s.add_argument("--max-per-role", type=int, default=300)
    s.add_argument("--seed", type=int, default=1)
    s.set_defaults(func=cmd_corpus)
    return p


def main(argv: list[str] | None = None) -> None:
    logging.basicConfig(
        level=os.environ.get("LOG_LEVEL", "INFO").strip(),
        format="%(asctime)s %(name)s %(levelname)s %(message)s",
    )
    args = build_parser().parse_args(argv)
    args.func(args)


if __name__ == "__main__":
    main(sys.argv[1:])
