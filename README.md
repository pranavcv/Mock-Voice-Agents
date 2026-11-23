# netra-voice-loadlab

**Just want mock endpoints for simulations?** `docker compose -f docker/simulation-mocks/docker-compose.yml up -d --build` gives you the mock agent (`ws://<host>:8765/ws?profile=realistic`) and mock STT/LLM/TTS (`http://<host>:8766/v1`) in one container: see [docker/simulation-mocks/README.md](docker/simulation-mocks/README.md).

Load-test the Netra voice simulation (netra-voice-agent, netra-bridge, netra-recorder) **without paying for providers**.
Everything outside those three services is replaced by mocks that speak the real wire protocols, so the services run
unmodified:

- **`loadlab aut`**: a mock agent under test for the bridge's custom websocket connector. It answers with real recorded
  speech, takes turns with its own VAD, gets interrupted, calls tools and sends the standard events, and measures our
  system from the outside (persona response time, uplink audio continuity).
- **`loadlab providers`**: fake OpenAI-compatible STT, LLM and TTS for nva, with realistic latency and fault
  injection. The LLM ends calls through nva's `end_call` tool.
- **`loadlab drive`**: plays the backend (room, Redis, dispatch) and holds N concurrent calls in steps. It collects
  nva's reports and LiveKit webhooks.
- **`loadlab verify`**: joins a run with the mock's per-call records and the recordings in S3.
- **`loadlab bench`**: load-tests the mock AUT itself.
- **`deploy/`**: compose stacks for the mocks (behind Caddy for `wss://`), Prometheus, Grafana, Netdata and cAdvisor,
  a livekit-server config and the "Voice load test" dashboard.

Read [docs/JOURNEY.md](docs/JOURNEY.md) for why it is built this way, [docs/GAPS.md](docs/GAPS.md) for what it does
not cover, and [docs/RUNBOOK.md](docs/RUNBOOK.md) to run a campaign.

## Quickstart (local, against real workers)

The `uv run` commands below are run from this repo; the three workers are started from netra-voice-subsystems.

```bash
uv sync                      # needs ../netra-voice-subsystems checked out (dev-only contract tests)
uv run loadlab corpus build --source librispeech --input raw/LibriSpeech --out corpus-data --max-per-role 300
uv run loadlab aut --corpus corpus-data --port 8765 &
uv run loadlab providers --corpus corpus-data --port 8766 &

# A local livekit-server (webhook to :8090), Redis and MinIO; then the three workers with LIVEKIT_*, REDIS_URL,
# COMMON_ENCRYPTION_KEY, NETRA_BACKEND_URL=http://127.0.0.1:8090 and S3_* set (see docs/RUNBOOK.md).
export LIVEKIT_URL=... LIVEKIT_API_KEY=... LIVEKIT_API_SECRET=... REDIS_URL=... COMMON_ENCRYPTION_KEY=...
uv run loadlab drive --aut-url "ws://127.0.0.1:8765/ws?profile=realistic" \
    --provider-url http://127.0.0.1:8766/v1 --steps 2 --hold 120 --max-duration 60 --out out/local
uv run loadlab verify --out out/local --aut-records out/aut-calls.jsonl --s3-bucket recordings
```

## Local stack against a local backend

`scripts/local-stack.sh` runs everything a local combat-ai-core backend needs for voice simulations: the LiveKit
container (`deploy/livekit-local.yaml`, webhooks to `localhost:3002`), the nva, bridge and recorder workers from
`../netra-voice-subsystems` (dev mode, configured from `../combat-ai-core/.env`), the mock AUT and the fake providers.

```bash
scripts/local-stack.sh up          # start (about 20 s); prints what to enter in the backend UI
scripts/local-stack.sh status
scripts/local-stack.sh logs nva    # or bridge, recorder, aut, providers; no argument follows all
scripts/local-stack.sh down        # stop workers and mocks; `down --all` also stops LiveKit
```

The backend's `.env` needs `LIVEKIT_URL=http://localhost:7880`, `LIVEKIT_API_KEY=devkey`, `LIVEKIT_API_SECRET=secret`
and `VOICE_SIM_RECORDER_AGENT_NAME=netra-recorder`. Logs, PIDs and mock call records are in `.local-stack/`.

## Both systems side by side (pair layout)

Both systems run at once in the isolated environment, each on its own 2 cores with 3 GiB (the three services share
theirs, as the single service's processes do). The backend's `VOICE_SIM_RUNTIME` decides which one gets calls.

```bash
# backend: ../combat-ai-core on feat/voice-sim-queue (apply its LOCAL ONLY stash to run it locally)
scripts/runtime.sh queue                     # sets VOICE_SIM_RUNTIME in its .env and (re)starts it on :3002
scripts/isolated.sh up pair --backend        # single service on cores 0-1, three services on 2-3, infra on 4-5
scripts/runtime.sh livekit                   # switch: new calls go to the three services
scripts/runtime.sh                           # show the current runtime
scripts/isolated.sh status                   # containers, CPU sets, each system's memory against its limit
scripts/run_one.sh <label> single|multi <dataset-id> <agent-id> "<agent name>" "<note>"   # a recorded run
```

Graphs: **http://127.0.0.1:13000** (Grafana, opens on "Systems: CPU and memory", no login to view):

- CPU as % of each system's CPUs, and in logical CPUs;
- memory used against the 3 GiB limit;
- out-of-memory kills and CPU pressure;
- the same per container.

The numbers come from each system's cgroup slice (`loadlab cgroups`, the `cgroups` service), the same source as
`docker stats`. Override the layout with `PAIR_SINGLE_CPUS`, `PAIR_MULTI_CPUS`, `PAIR_INFRA_CPUS` and `PAIR_MEM`.

## Talk to the mock agent yourself

A browser page that sends your microphone to the mock agent and plays back what it says. Use it to hear what the
mock sounds like and check that it is up. It does not understand you: it waits for you to stop talking, then plays
its next pre-recorded line.

```bash
scripts/isolated.sh up pair --backend        # or up single|multi: the mock runs in every layout
python3 -m http.server 8099 --bind 127.0.0.1 -d tools
```

1. Open **http://127.0.0.1:8099/talk-to-mock.html**, click **Call** and allow the microphone.
2. Speak, then pause; it answers. The log shows its events, including the text of each line.
3. Click **Hang up** to end the call. It also hangs up by itself after 6-14 of its own turns.

- **Headphones:** use them, or its voice feeds back into your microphone.
- **Address:** the page connects to `ws://172.30.0.20:8765/ws?profile=realistic`. Edit it to try another profile
  from `profiles/aut.yaml`, e.g. `?profile=minimal`. Keep the 16 kHz default (no `sr=`): the page sends and plays
  16 kHz audio.
- **Why the local server:** browsers allow the microphone only on `localhost` or HTTPS, so the page must be served,
  not opened as a file.

## Development

```bash
uv run ruff format . && uv run ruff check . && uv run pyright && uv run pytest
python deploy/grafana/dashboard.py   # regenerate the dashboard JSON after editing panels
```

- Tests build a small synthetic corpus, so nothing needs to be downloaded.
- `tests/test_contract.py` imports the bridge from `../netra-voice-subsystems/netra-bridge`. Switch that path
  dependency to a git rev once the events refactor is merged.

## Corpus licences

The audio is never committed. `corpus-data/ATTRIBUTION.txt` records the source:
- DailyTalk is CC BY-SA 4.0;
- LibriSpeech is CC BY 4.0.

Both are used for internal load testing only.
