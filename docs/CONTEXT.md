# Working context: voice-simulation load testing and the architecture comparison

Start here. State of the work as of **2026-11-22, early morning (UTC)**: the goal, what exists, how to run it, the exact
state of the machine, decisions, and what is next. Results are in [REPORT.md](REPORT.md). Other references:
[README](../README.md) (commands), [JOURNEY](JOURNEY.md) (why the mocks are built this way), [GAPS](GAPS.md)
(what is not covered, known issues), [RUNBOOK](RUNBOOK.md) (staging campaign, not started).

**Update 2026-11-22 (afternoon IST): the single service is being built for production.** Queue dispatch (BullMQ),
pub/sub live listen, the bridge's standard events and in-call S3 WAV recording are built on `feat/queue-runtime`
(netra-voice-agent, worktree `../netra-voice-agent-queue`) and `feat/voice-sim-queue` (combat-ai-core, worktree
`../combat-ai-core-queue`), and tested end to end with the mocks: see [QUEUE-RUNTIME.md](QUEUE-RUNTIME.md). The
machine state below is from before; now the backend on :3002 is `scripts/backend.sh queue` and the isolated env is
in backend mode with the single image `loadlab-sut/single:f84d7d125a` (`SINGLE_DIR=../netra-voice-agent-queue`).
**Stopped 2026-11-22 evening** for a shutdown: backend off, isolated env `down --all` (volumes kept). To resume: `scripts/backend.sh queue`, then `SINGLE_DIR=../netra-voice-agent-queue scripts/isolated.sh up single --backend`.

---

## 1. The goal

**Compare the two voice-simulation architectures and recommend one.** The output is a report that leaves its reader
knowing which system to use, which is better on what, how each scales, and the advantages and disadvantages of each.

| | Single service | Three services (subsystems) |
| --- | --- | --- |
| Repo | `../netra-voice-agent`, branch `loadlab` (based on `feat/livecall`) | `../netra-voice-subsystems`, branch `loadlab` |
| Shape | One HTTP worker (`POST /simulations`), one OS process per call from a preloaded fork server; the agent's websocket connects straight to it | Three LiveKit agent workers in one LiveKit room per call: nva (persona), bridge (agent under test), recorder (stereo MP3 to S3) |
| Dispatched by | combat-ai-core `loadlab-single-service` (old path; `develop` removed it in `677ee660`) | combat-ai-core `develop` |

**Out of scope:** the older single service on `dev` (several calls in one Python process). Only the process-per-call
version (`feat/livecall`) is tested.

Why audio matters: an earlier load test of the (shared-process) single service "worked" but the audio stuttered.

**Where we are: tests done, final report written** ([REPORT.md](REPORT.md), recommendation: the single service).
Both systems were brought to parity (custom websocket, Vapi, LiveKit agents; same report, recordings, end reasons,
post-call state), real-agent runs were made (Vapi "Marlo-vapi", LiveKit "pranav loan agent"), the mock was made
realistic (continuous audio + firehose events, within 10-20% of a real Vapi call), and an overnight campaign ran
(product-path bursts, stutter waves, 30-minute soaks). One open item needs the user: an unattended Vapi call per
system to settle the single service's backend cost on Vapi (REPORT.md 3.3).

**Headline:** on 3 cores / 6 GiB the three services carry 10 calls with clean audio, the single service 40; per extra
call 0.38-0.47 vs 0.08-0.11 cores and ~180 vs ~64 MiB; the three services lose calls in bursts (LiveKit refuses
dispatch above `load_threshold` 0.7, 9 of 16 calls in 4-call bursts) and report broken-audio calls as completed.

**Run records:** every run is a folder `out/iso/<label>-<time>/` (manifest, resources, items, reports, logs, audio,
cpu-window); index of every run in `out/iso/LEDGER.md` (product-path runs, then the driver waves and soaks) and `out/iso/campaign-night.log`; container logs and the Prometheus data for the night in `out/iso/campaign-archive-20261122/` (service logs for the driver waves were not kept). `out/` is gitignored: this laptop holds the only copy.
`out/iso/` is ~6.6 GB (raw received audio per call); keep the real-agent runs (`real-*`, `vapi4-*`, `lk4-*`).
Scripts: `scripts/backend.sh single|multi|stop` (switch the backend, timestamped log), `scripts/run_one.sh`
(one product-path run, recorded and collected), `scripts/collect_run.py`, `scripts/wait_run.sh`,
`scripts/mcp_local.py` (local MCP), `scripts/campaign_night.sh`, `scripts/campaign_soak.sh`.

---

## 2. State of the machine right now (read this before running anything)

| Thing | State |
| --- | --- |
| Backend on :3002 | **The old branch** (`../combat-ai-core-single`, `loadlab-single-service` `8b17a114`), started by `scripts/backend.sh single`, log `.isolated/backend-single-<time>.log`. Switch with `scripts/backend.sh multi` |
| Isolated env | Up, **driver mode**, **three services** (`6187bf73f6`); single image `loadlab-sut/single:8606b2b290`. For UI runs: `scripts/isolated.sh up single --backend` (matches the backend running) or `up multi --backend` after `scripts/backend.sh multi` |
| Local stack (`scripts/local-stack.sh`) | Down (`up` of the isolated env stops it; they would compete for CPU and port 7880) |
| Frontend | The user's, on :3000 |
| Backend UI config changed | Provider "mock-models" base URL is `http://172.30.0.21:8766/v1` (was `http://127.0.0.1:18866/v1`, needed again for the local stack). Agent "Iso mock agent" = `ws://172.30.0.20:8765/ws?profile=realistic` (the old "Realistic Agent Mock" was replaced) |
| Old stack | `egress-memtest` compose project stopped (not removed): `docker compose -p egress-memtest start` |
| Disk | `out/iso/` holds ~6.6 GB of run data (raw audio per call); delete old mock runs when no longer needed, keep the real-agent ones |

**Switch the backend** (only one runs on :3002):

```bash
# stop whichever runs (the process group of the node process listening on :3002)
kill -INT -- -$(ps -o pgid= -p $(ss -ltnpH 'sport = :3002' | grep -oE 'pid=[0-9]+' | head -1 | cut -d= -f2) | tr -d ' ')
# three services (develop), from the main checkout; VOICE_SIM_RUN_CONCURRENCY does NOT limit calls in flight
cd ../combat-ai-core && npm run start:dev
# single service (old branch + nva report), from the worktree
cd ../combat-ai-core-single && API_BASE_URL=http://host.docker.internal:3002 \
  VOICE_SIM_WORKER_BASE_URL=http://localhost:18080 npm run start:dev
```

Then `scripts/isolated.sh up multi --backend` or `up single --backend` to match.

---

## 3. What is built (this repo, `main`, local only)

| Piece | Command | What it is |
| --- | --- | --- |
| Mock agent under test | `loadlab aut` | Custom websocket protocol, recorded speech, own VAD and turn-taking, tool calls, hangs up, chaos faults. Measures persona response time and gaps in the audio it receives. One JSON line per call. Profiles in `profiles/aut.yaml` (`?profile=`) |
| Fake providers | `loadlab providers` | OpenAI-compatible STT / streaming LLM (emits nva's `end_call`) / TTS (corpus clips) / `/v1/responses`. Profiles by model name (`profiles/providers.yaml`) |
| Corpus | `loadlab corpus build` → `corpus-data/` (git-ignored) | Pre-rendered clips; local one is Mini LibriSpeech |
| Load driver | `loadlab drive` | Plays the backend: `--system multi` (room, Redis, three dispatches) or `--system single` (`POST /simulations`; report and audio come back to its sink). Closed-loop steps or spike, `--max-calls`, `--nva-config` (one config or a list used in turn, e.g. `profiles/compare-20.json` mirrors the UI dataset) |
| Verifier | `loadlab verify` | Joins a run with the mock's records and S3 recordings |
| Resources | `loadlab resources sample / summarize` | Per-container CPU, working-set memory, processes, CPU pressure from cgroup v2; `--host NAME=PGID` adds a host process group (the backend and its ffmpeg runs). Summary per calls in flight, marginal cost, and CPU-seconds per call including work after calls end |
| Isolated env | `scripts/isolated.sh` | Section 4 |
| Local stack | `scripts/local-stack.sh up/down/status/logs` | Three services in dev mode on the host against the local backend (pinned LiveKit, `uv sync --frozen`, metrics ports 9100/9102/9103) |
| Audio check | `loadlab audio analyze --dir <run>/audio` | Rebuilds what a listener with a 60 ms buffer hears from the mock's saved audio (`--save-audio`, always on in the isolated env), writes a WAV per call, and counts dropouts inside speech: `late` (underrun) and `silent` (digital silence inside speech). `audio.json` per run with each call's worst moments. Validated by listening: the dropouts it found were audible, its clean calls were clean |
| Mock self-test | `loadlab bench` | Checks the mock is not the bottleneck (~150 calls per replica) |
| Deploy files | `deploy/` | Isolated env (`deploy/isolated/`), staging compose (mocks, observability, node agents), Grafana dashboard |
| Tests | `uv run pytest` | 73 tests, including contract tests against the bridge's own event models |

Checks: `uv run ruff format . && uv run ruff check . && uv run pyright && uv run pytest`.

---

## 4. The isolated environment (`scripts/isolated.sh`, `deploy/isolated/`)

```bash
scripts/isolated.sh build [multi|single|mocks|all]   # images tagged by commit; refuses uncommitted code
scripts/isolated.sh up multi|single [--backend]      # infra + that system (stops the other, and the local stack)
scripts/isolated.sh drive multi|single <label> [loadlab drive options]   # driver mode only
scripts/isolated.sh record start <label> | stop      # for runs started elsewhere (the UI)
scripts/isolated.sh status | down [--all]
```

- **Fairness:** the system under test gets whole cores 0-2 (`SUT_CPUS=0-2,6-8`) and 6 GiB (`SUT_MEM_TOTAL`; three
  services split 50/25/25); everything else (LiveKit, Redis, MinIO, mocks, Prometheus, Grafana, the driver) on cores
  3-5. Same warm processes (`WARM_CALLS=2`), drain 30 s, log level. Host processes (IDE, browser, backend) are not
  pinned: close what you can before a measured run.
- **Driver mode** (default): the driver plays the backend. LiveKit on 17880, Redis 16379, MinIO 19000, single
  service 18080, sink 8091. Results in files only.
- **Backend mode** (`--backend`): a local combat-ai-core on :3002 dispatches (UI runs). LiveKit takes :7880 with the
  backend's keys and sends webhooks to it; the three services use the backend's Redis, MinIO and API (they join
  `combat-ai-core_default`); the single service uses the backend's provider-config key. Values come from
  `../combat-ai-core/.env` via `scripts/backend_env.py`, never printed. Mocks have fixed addresses the backend stores:
  agent `ws://172.30.0.20:8765/ws?profile=...`, provider `http://172.30.0.21:8766/v1`.
- **Every run** writes `out/iso/<label>-<time>/`: `manifest.json` (images, CPU sets, limits), `resources.jsonl/.json`,
  the mock's `aut-calls.jsonl`, `audio/` (the received audio per call, raw and as WAV) with `audio.json` (dropout
  analysis), and for driver runs `calls.jsonl`, `summary.json`, `verify.json`. `record stop` and `drive` collect and
  analyze the audio automatically.
- **Stutter campaign used:** `scripts/isolated.sh drive <system> <label> --steps N --max-calls N --hold 900
  --launch-rate 20 --max-duration 90 --call-timeout 300` (one wave of N calls at once, default scenario without
  background noise so `silent` dropouts are detectable).
- **Metrics:** Prometheus :19090 scrapes the mocks, LiveKit, the three services' workers (9100/9102/9103) and the
  single service (9104, `nva_single_*`). Grafana :13000 (admin, `GRAFANA_PASSWORD` in `.isolated/env`).
- **Pinned images:** livekit-server v1.13.11, redis 7.2.4, MinIO by digest (no release tags on Docker Hub any more),
  Prometheus 2.55.1, Grafana 11.3.1. cAdvisor is not used (cannot see containers on Docker 29).

**UI runs:** datasets "loadlab compare 20 (mock)" (40 items) and "loadlab cost 4 (mock)" (4 items), agent "Iso mock
agent", persona "Mock guy1", provider "mock-models" (all stages). Trigger from the UI or the local MCP
(`netra-local-server`, `trigger_voice_simulation`). The backend starts all items of a run at once, so the dataset
size is the concurrency.

---

## 5. Branches and commits (local, not pushed)

| Repo | Branch | Head | Contents |
| --- | --- | --- | --- |
| netra-voice-loadlab | `main` | latest | This repo |
| netra-voice-subsystems | `loadlab` (checked out) | `0fdc288` | `develop` `7faf2ac` + `68ecbbe` standard event vocabulary + `0fdc288` `PROMETHEUS_PORT`. `feat/standard-events` holds `68ecbbe`; `stash@{0}` (older copy) and branch `worktree-agent-a7dad90c088b3838c` can be deleted |
| netra-voice-agent | `loadlab` (checked out) | `e404e3b` | `feat/livecall` `609be1f` + `27bf05c` standard websocket vocabulary, `cd43d4c` SDK 1.8.11 / Python 3.13 + preload list + `ORT_DISABLE_TELEMETRY`, `dcc54a9` metrics, `6d285bf` nva-format report, `e404e3b` audio under the run item. 535 tests |
| combat-ai-core | `develop` (checked out, main checkout) | `489305ff` | `08bcfc94` + `a2328c09` nva turn text (field map) + `d2e05b60` MCP `netra_create_voice_agent` + `0b519983` SkipAudit on voice callbacks + **`489305ff` LOCAL ONLY, DO NOT SHIP** (SSRF off, license guard off, action-logs flag; `grep -rn LOCAL-ONLY src`) |
| combat-ai-core | `loadlab-single-service` (worktree `../combat-ai-core-single`) | `8b17a114` | `6622ffc2` + `5da92454` accept nva's report on the single-service callback + `0eda4105` nva turn text + `202bcdbe` MCP `netra_create_voice_agent` + **`8b17a114` LOCAL ONLY, DO NOT SHIP** (same three edits). `node_modules` is a symlink to the main checkout's; `.env` is a copy |
| combat-ai-core | `loadlab-multi-service` | `08bcfc94` | Same as `develop`; unused |

No schema differences between `loadlab-single-service` and `develop`: both share the backend database.
**Before merging anything from these branches, drop the `chore(local): LOCAL ONLY` commit.** The repo's pre-commit hook (`npm ci`, build, full jest) cannot pass with SSRF off, so loadlab commits there use `--no-verify`.
`git fetch` here: `git -c credential.helper='!gh auth git-credential' fetch`.

---

## 6. Decisions

- **Single service = `feat/livecall`** (process per call); `dev` is out of scope.
- **The report lives in this repo** as Markdown ([REPORT.md](REPORT.md)); a final artifact only when the user says
  the tests are done.
- **Single-service parity:** done: standard events, nva report, metrics, SDK 1.8.11 / Python 3.13. **Not doing:**
  continuous silence frames (the ~300 ms gaps stay, measured not fixed), the loop-monitor switch (stalls only during
  the start burst, no crashes).
- **UI comparisons go through the isolated env in backend mode**, with the old backend for the single service.
- **Metrics from smoke tests are told to the user, not written into the README.**

---

## 7. Open items and next steps

1. **Settle the Vapi backend figure** (needs the user's go: ~4 Vapi minutes): one unattended Marlo-vapi call per
   system with `scripts/run_one.sh`, nothing else running, UI closed.
2. **Present the recommendation** (REPORT.md; a shareable deck/page was published from it).
3. If the single service is chosen: REPORT.md section 7 (backend dispatch path, 503 + Retry-After, retry on reset,
   sizing at ~28 calls per 6 vCPU).
4. Findings to fix either way: REPORT.md section 6.
5. Housekeeping: drop `chore(local): LOCAL ONLY` commits before merging backend branches; restore the "mock-models"
   URL for the local stack; `voice-ai-eval/voice-agent/.env` points at the local backend (backup
   `.env.bak-loadlab-*`): restore it when done; delete old mock run folders under `out/iso/`.
