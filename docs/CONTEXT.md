# Working context: voice-simulation load testing and the architecture comparison

Start here. This is the state of the work as of 2026-11-20: what we are trying to find out, what exists, how to run
it, what we learned, and what is next. Shorter references: [README](../README.md) (commands),
[JOURNEY](JOURNEY.md) (why the mocks are built this way), [GAPS](GAPS.md) (what is not covered, known issues),
[RUNBOOK](RUNBOOK.md) (the staging campaign).

---

## 1. The goal

**Compare the two voice-simulation architectures and recommend one.** The output is a report that leaves its reader
knowing which system to use, which is better on what, how each scales, and the advantages and disadvantages of each.

| | Single service | Three services (subsystems) |
| --- | --- | --- |
| Repo | `../netra-voice-agent`, **`feat/livecall` only** (its `loadlab` branch) | `../netra-voice-subsystems` |
| Shape | One HTTP worker (`POST /simulations`). It runs the whole call: persona pipeline (STT, LLM, TTS) and the connection to the agent under test (AUT) | Three LiveKit agent workers in one **LiveKit room per call**: `netra-voice-agent` (nva, the persona), `netra-bridge` (connects the AUT), `netra-recorder` (stereo MP3 to S3) |
| Calls per process | One OS process per call, forked from a preloaded forkserver, with warm idle processes (`IDLE_CALL_PROCESSES`, default 2) and a cap per replica (`MAX_CONCURRENT_SESSIONS`) | One OS process per call, per service: 3 processes per call |
| Extra infrastructure | None for websocket agents | A LiveKit server, Redis (per-run config), S3 (recordings) |
| Dispatched by | The backend at commit `6622ffc2` and earlier (`VOICE_SIM_WORKER_BASE_URL`) | The current backend (removed the single-service path in `677ee660`) |

**Out of scope:** the older single service on `dev`, where several calls share one Python process. It is not tested
and not compared.

Why this matters: a friend's earlier load test of the single service "worked" but the **audio stuttered** (that was the
shared-process version; process per call is meant to fix it). Audio quality under load is a first-class metric here,
not an afterthought.

**Order of work:**
1. The subsystems with the current setup.
2. The single service, after bringing it to functional parity.
3. The comparison and the report.

All testing is done from **this repo** (netra-voice-loadlab), with everything outside the systems under test
mocked.

---

## 2. What is built (in this repo)

Committed on `main` (local only, no remote yet).

| Piece | Command | What it is |
| --- | --- | --- |
| Mock AUT | `loadlab aut` (:18865 locally) | A fake customer agent on the custom websocket protocol (`netra-voice-subsystems/docs/websocket-protocol.md`). It answers with **real recorded speech**, takes turns with its own VAD, can be interrupted, calls tools, sends standard events, hangs up, and runs chaos faults. It measures the system from outside: persona response time, uplink frame gaps. One JSON line per call. |
| Behaviour profiles | `profiles/aut.yaml` | Chosen per agent with `?profile=` on the websocket URL: `default`, `realistic`, `minimal`, `no-transcripts`, `firehose`, `telephony`, `hd`, `talkative`, `slow`, `chaos`. Query overrides: `sr`, `turns`, `events`, `silence`, `tool_p`, `think_ms`, `endpoint_ms`, `frame_ms`, `seed`. |
| Fake providers | `loadlab providers` (:18866) | OpenAI-compatible: `/v1/chat/completions` (streaming; emits nva's `end_call` tool by a hazard rule), `/v1/responses` (the backend's LangChain client uses it, including the provider-key check), `/v1/audio/speech` (MP3/PCM/WAV, SSE or raw), `/v1/audio/transcriptions`. Realistic latency and fault injection. The `model` name picks a profile (`profiles/providers.yaml`: `loadlab-fast`, `-slow`, `-flaky`, `-short`). Unknown routes are logged as `no fake for ...`. |
| Corpus | `loadlab corpus build` → `corpus-data/` (git-ignored) | Pre-rendered clips: PCM at 8/16/24/48 kHz plus 24 kHz MP3. The local one is built from Mini LibriSpeech (300 clips per role, 818 MB). DailyTalk (real dialogue) is preferred for the real campaign but needs a manual Google Drive download. |
| Load driver | `loadlab drive` | Plays the backend for either system: `--system multi` (room, Redis, three dispatches) or `--system single` (`POST /simulations`, report and audio stream back to the sink, 503 recorded as `rejected`). Closed-loop concurrency steps or a spike. Writes `calls.jsonl`, `calls.csv` and `summary.json`. |
| Resources | `loadlab resources sample / summarize` | Per-container CPU, memory (working set), processes and CPU pressure from cgroup v2, per number of calls in flight, with the marginal cost per call. Replaces cAdvisor, which cannot read Docker 29's containerd image store. |
| Isolated env | `scripts/isolated.sh build / up multi\|single / drive / status / down` | Section 7, Phase C. |
| Verifier | `loadlab verify` | Joins a run with the mock's records and S3 recordings: response times, gaps, recordings present, size check, both channels audible. |
| Mock self-test | `loadlab bench` | N fake bridges against the mock AUT, to check the mock is not the bottleneck. |
| Local stack | `scripts/local-stack.sh up/down/status/logs` | Runs everything a local backend needs (see section 3). |
| Deploy files | `deploy/` | Compose for mocks behind Caddy, observability (Prometheus, Grafana, Netdata, cAdvisor), node agents; `livekit-local.yaml`; the Grafana dashboard (`deploy/grafana/dashboard.py` generates it); Netdata process groups. |
| Tests | `uv run pytest` | 67 tests, including contract tests that validate every mock event against the bridge's own models (the bridge is a path dev-dependency on `../netra-voice-subsystems/netra-bridge`). |

Checks: `uv run ruff format . && uv run ruff check . && uv run pyright && uv run pytest`.

---

## 3. Running the subsystems locally against your backend

```bash
cd ~/Desktop/KV/Netra/netra-voice-loadlab
scripts/local-stack.sh up        # LiveKit container, nva + bridge + recorder, mock AUT, fake OpenAI (~20 s)
scripts/local-stack.sh status
scripts/local-stack.sh logs nva  # nva | bridge | recorder | aut | providers; no argument follows all
scripts/local-stack.sh down      # `down --all` also stops LiveKit
docker compose -f deploy/docker-compose.node-agents.yml up -d netdata   # live per-service CPU/memory
```

Then start the backend (`combat-ai-core`, `npm run start:dev`, port 3002) and the frontend yourself.

**Wiring (current state of the machine):**

| Thing | Value |
| --- | --- |
| LiveKit | Container `netra-livekit-dev`, `http://localhost:7880`, keys `devkey` / `secret`, webhooks to `http://host.docker.internal:3002/voice-simulation/livekit/webhook` (config `deploy/livekit-local.yaml`; delivery verified) |
| Workers | `dev` mode, from `../netra-voice-subsystems` (whatever is checked out there). Env generated from `../combat-ai-core/.env` into `.local-stack/worker.env` (chmod 600): backend Redis on `127.0.0.1:6380`, the backend's encryption key, MinIO `127.0.0.1:9003` bucket `dev-bucket`, `NETRA_BACKEND_URL=http://localhost:3002`. Bridge and recorder run with `LIVEKIT_AGENTS_PRELOAD_LOCAL_INFERENCE=0`, as in their images |
| Mocks | AUT `ws://127.0.0.1:18865/ws?profile=<name>`; OpenAI base URL `http://127.0.0.1:18866/v1` |
| Netdata | `http://localhost:19999` → Applications: groups `nva`, `bridge`, `recorder`, `loadlab-aut`, `loadlab-openai`, `livekit` (a worker's group includes its per-call job processes) |
| Logs and records | `.local-stack/*.log`; mock per-call records in `.local-stack/aut-calls.jsonl`. Filter one call with `grep <testRunItemId> .local-stack/*.log` |

**Backend `.env` changes made** (`combat-ai-core/.env`, backup at `.env.bak-loadlab`; the file is not tracked):
`LIVEKIT_URL=http://localhost:7880`, `LIVEKIT_API_KEY=devkey`, `LIVEKIT_API_SECRET=secret`,
`VOICE_SIM_RECORDER_AGENT_NAME=netra-recorder` (the backend default `recorder` would never be dispatched),
`VOICE_SIM_NVA_AGENT_NAME`, `VOICE_SIM_BRIDGE_AGENT_NAME`, and `VOICE_SIM_TIMEOUT_GRACE_MS` 60000 → 180000. Database
migrations were run (`npm run migration:run:all`); before that, agent listing and audit logs failed.

**In the backend UI:**
- **Provider:** adapter `openai`, any non-empty key, Advanced → Base URL `http://127.0.0.1:18866/v1`. Use `127.0.0.1`:
  `localhost` fails the backend's URL validation. Check whether yours ("mock-models") was saved after the
  `/v1/responses` fix.
- **Persona:** STT `whisper-1`, LLM `gpt-4o-mini` (or `loadlab-short`), TTS `gpt-4o-mini-tts`, voice `alloy`.
- **Agents (voice, websocket, no auth token):** `Realistic Agent Mock` exists. Planned: `Minimal`, `Firehose`,
  `Talkative`, `Slow`, `Chaos` `Agent Mock`, each `ws://127.0.0.1:18865/ws?profile=<name>`. Agent listings hide
  the query string (display only; the backend stores the full URL).
- **Concurrency:** the backend runs up to `VOICE_SIM_RUN_CONCURRENCY=20` calls at once. On this laptop, use about 8
  (see section 5).

**Local MCP (`netra-local-server`):** reconnect it with `/mcp` once the backend is up. It can list agents, providers
and personas, create personas and scenarios, trigger voice simulations and read test runs. It **cannot** create voice
websocket agents: `create_remote_agent` is for text agents and refuses `127.0.0.1`.

---

## 4. Branches (local only, not pushed; state as of 2026-11-21)

| Repo | Branch | Contents | Purpose |
| --- | --- | --- | --- |
| netra-voice-subsystems | `loadlab` (**checked out**) | `develop` `7faf2ac` (latest as of the 2026-11-21 fetch) + `68ecbbe` standard AUT event vocabulary + `0fdc288` `PROMETHEUS_PORT` (cherry-picked from `feat/prometheus-port`; CHANGELOG conflict kept both entries). `make check` passes | The three-service system under test |
| netra-voice-agent | `loadlab` (**checked out**) | `feat/livecall` `609be1f` + `27bf05c` standard websocket vocabulary. `feat/livecall`: process per call, forkserver, listen rooms. Without `dev`'s Smallest AI, custom tone and Murf (not needed for the test; merging conflicts) | The single service under test |
| combat-ai-core | `loadlab-multi-service` | `develop` `08bcfc94`. `origin/develop` has 5 newer commits, one in `voice-simulation` (list pagination) | Backend for the subsystems runs |
| combat-ai-core | `loadlab-single-service` | `6622ffc2` (parent of `677ee660`, which removed the worker path). Older schema: **needs its own database** | Backend that dispatches to the single service (chosen over `feat/livecall` below) |
| combat-ai-core | `feat/livecall` | `e01b48ff`: live listen on top of a feature branch with 18 unrelated commits | Not used for the test; switch to it only to listen to single-service calls live |

- `feat/standard-events` holds the events commit `68ecbbe`. `stash@{0}` in netra-voice-subsystems is an older subset
  of it and can be dropped. The empty branch `worktree-agent-a7dad90c088b3838c` can be deleted.
- The loadlab contract tests import the bridge from the netra-voice-subsystems working tree, so they test whatever is
  checked out there (`loadlab`).
- `git fetch` works here through `gh`: `git -c credential.helper='!gh auth git-credential' fetch`.

### Runtime pinning (what actually runs)

- `scripts/local-stack.sh` runs the workers from the netra-voice-subsystems checkout, runs `uv sync --frozen` before
  each start (so their dependencies always match the lockfiles; livekit-agents 1.8.11, Python 3.13), prints the branch
  and commit, and sets `PROMETHEUS_PORT` 9100 / 9102 / 9103 (`status` checks each `/metrics`).
- LiveKit is pinned to `livekit/livekit-server:v1.13.11` (same as staging); a container from another image is
  recreated on `up`. It used to run an unpinned `latest` pulled two months earlier.
- The workers are not containers locally, so no worker image can be stale. Images to rebuild before Phase C: the
  single service's `netra-voice-agent-voice-agent:latest` is 7 weeks old (from `dev`, not `feat/livecall`), and
  `netra-voice-loadlab:local` predates the first commit.
- A leftover `egress-memtest` compose stack (old `recorder-memtest:local` image, host network, 1 CPU) was running for
  31 h and was stopped (not removed): `docker compose -p egress-memtest start` brings it back.

---

## 5. What we measured so far (laptop, dev mode, local LiveKit)

These are relative numbers for sanity, not for sizing (one 12-core laptop shared by everything, no CPU limits).

- **Correctness:** about 90 calls end to end through the real nva, bridge and recorder against the mocks.
  - Reports arrived with valid callback tokens.
  - Recordings were present at 99% of the expected size, with both channels audible.
  - `goal_reached` / `goal_not_reached` came through the fake LLM's `end_call`; `aut_ended_the_call` came from the
    `realistic` profile.
  - 48 kHz and `firehose` agents ran clean.
- **Cost per call** (ramp 1/3/5/8 concurrent, PSS memory, per-process CPU):

  | Service | Idle (3 warm processes) | Per extra call |
  | --- | --- | --- |
  | nva | 959 MiB | +145 MiB, +0.13 cores |
  | bridge | 313 MiB | +115 MiB, +0.10 cores |
  | recorder | 313 MiB | +126 MiB, +0.10 cores |
  | **total** | **~1.6 GiB** | **~385 MiB, ~0.33 cores** |

- **Quality, 1 → 8 calls:**
  - persona response p95 went from 3.13 s to 3.43 s; the median stayed at 2.6 s (includes nva's 2 s endpointing);
  - 3 uplink gaps over 100 ms, all at 8 calls.
- **Mock cost:** about 0.4% of a core per call, and 0.63 cores for 150 connections in one process. Scale out past
  about 150 calls per replica.

---

## 6. Findings (details and fixes in GAPS.md)

1. **nva ends a call as `silence` while the AUT is mid-monologue** (batch STT). The silence clock resets only when
   the AUT *starts* speaking and when a transcript arrives (`netra-voice-agent/src/netra_voice_agent/call/session.py`
   around 347-364). Any AUT utterance longer than `silenceTimeoutMs` cuts the call. Reproduced 3 times. Not fixed.
2. **livekit-server silently loses dispatches**, in about 4% of local calls (3 of 69). It logs `no servers available
   (received 1 responses)` for all three agents within 10 ms and never retries; the room just expires. The workers
   are not at fault (dev mode always reports them available). Root cause unknown. The production impact is items
   hanging until the backend's backstop fails them. Suggested: the backend checks the agents joined within ~15 s and
   re-dispatches.
3. **The backend's webhook handler still uses the old recorder identity `netra-egress`**
   (`combat-ai-core/src/voice-simulation/constants/voice-sim.constants.ts:70`). A recording failure no longer ends
   the call or fails the item. A one-line fix to `netra-recorder`; not done.
4. **nva preloads about 400 MiB of models it never uses** (`LIVEKIT_AGENTS_PRELOAD_LOCAL_INFERENCE` is off only for
   the bridge and recorder). To confirm with an A/B run.
5. **The bridge and recorder cost about 115-126 MiB per call just to relay or record audio** (a full Python process
   per call). Running their jobs in a thread executor might cut this a lot. Worth testing; it decides pod counts.
6. **Single service, from its own docs:** a starved event loop drops persona audio. That was the shared-process version;
   whether process per call removes the stutter is one of the things this test measures.

---

## 7. The plan

### Phase A: subsystems (current setup)
1. **Script-triggered runs through the backend**, so every call appears in the UI with its recording and
   transcript, and you can listen. The script creates test runs over the backend API (or the MCP's
   `trigger_voice_simulation`). Concurrency is set by `VOICE_SIM_RUN_CONCURRENCY`, step by step.
2. **Measure stutter objectively** (to build):
   - the mock AUT saves the persona audio it received as a WAV per call (`--save-audio`): what a customer's agent
     actually heard;
   - a dropout detector (speech, a sudden 10-100 ms hole, speech) on that audio and on the recordings: dropouts per
     minute of speech;
   - finer frame jitter in the mock (gaps over 30 ms, p99 interval), not only gaps over 100 ms.
3. **Run the test set** (section 8) and record results.

### Phase B: single service
1. **Bring `netra-voice-agent` (branch `loadlab`) to functional parity** with the subsystems. The gap list is
   section 9.
2. **Backend:** `combat-ai-core` branch `loadlab-single-service`, with its own database, or the driver posting
   `/simulations` directly and catching its callback. Results then come from files, and audio from the mock's saved
   WAVs and the worker's own recordings.
3. **Same tests, same mocks, same scenarios.**

### Phase C: compare and write the report
**Isolated Docker environment, built** (`deploy/isolated/compose.yml`, `scripts/isolated.sh`; smoke-tested on both
systems on 2026-11-21):
- one compose project (`loadlab-iso`) on its own network (`172.30.0.0/24`); each system is a profile and only one
  runs at a time (`up` stops the other, and the local stack);
- the system under test on whole cores 0-2 (`SUT_CPUS=0-2,6-8`), memory `SUT_MEM_TOTAL` (6 GiB: all of it for the
  single service; 50/25/25 over nva, bridge and recorder);
- LiveKit, Redis, MinIO, the mocks, Prometheus, Grafana and the driver on cores 3-5. LiveKit's cost is reported with
  the three services' cost, not inside their budget;
- same for both: warm processes per call slot (`WARM_CALLS=2`: `NUM_IDLE_PROCESSES` / `IDLE_CALL_PROCESSES`), drain
  30 s, log level, the call the driver sends (scenario, persona, limits, pipeline);
- images tagged with each repo's commit (`build` refuses uncommitted code); each run writes `manifest.json` (images,
  CPU sets, limits, arguments) next to `calls.jsonl`, `summary.json`, `verify.json`, `resources.json` and the mock's
  records, under `out/iso/<label>-<time>/`;
- host ports: LiveKit 17880, Redis 16379, MinIO 19000, single service 18080, Prometheus 19090, Grafana 13000, sink
  8091. Secrets in `.isolated/env` (generated, git-ignored).

Limits: other processes on the laptop (IDE, browser, backend) are not pinned and can land on the SUT cores; close what
you can before a measured run. The single service's recording goes to the driver's sink as raw PCM (counted, not
stored), the three services' to MinIO as MP3.

---

## 8. Metrics and tests (identical for both systems)

**Metrics**

| Area | Metrics |
| --- | --- |
| Capacity | Max concurrent calls before quality breaks (the knee); calls per core; calls per GB |
| Cost per call | Marginal CPU and memory per call, idle baseline. Subsystems include LiveKit, Redis and S3 |
| Audio quality | Persona response time p50/p95; dropouts per minute; frame jitter; interruption handling |
| Reliability | % calls completing correctly; failure types; lost or stuck calls; behaviour under agent or provider faults |
| Startup | Dispatch → first audio, at rest and during a spike |
| Isolation | Does one bad call hurt others (crash, CPU spike, heavy events)? |
| Scaling | What sets capacity; pods per N calls; drain and restart |
| Operations (qualitative) | Moving parts, deploy complexity, observability, failure modes |

**Tests**
1. **Baseline:** 1 call at a time.
2. **Ramp:** 1 → 5 → 10 → 20 → … until quality breaks.
3. **Soak:** about 1 h at 70% of the knee.
4. **Spike:** 0 → N calls in 30 s.
5. **Faults:** `chaos` agent profile, `loadlab-flaky` provider.
6. **Noisy neighbour:** heavy calls (`firehose`, `talkative`) mixed with normal ones.

---

## 9. Single service: gaps to close for parity

Re-checked on 2026-11-21 against what we test: netra-voice-agent `feat/livecall` `609be1f` (its `loadlab` branch).
"A" is the single service, "B" the subsystems (`loadlab`). Paths are at `609be1f`. Code was read, not run; line
numbers are approximate.

**Verdict (updated 2026-11-21):** A now speaks B's event vocabulary (`27bf05c` on A's `loadlab`) and runs end to end
in the isolated environment. Still open: SDK pinning (item 4) and the SHOULD items, which decide how fair the
comparison is.

### MUST (to make the test possible and fair)

Items 1-3 are **done** in `27bf05c` ("speak the bridge's standard websocket vocabulary"): `call.started` reads
`platformSessionId` and `sampleRate`, `call.session` names the call late, and the uploader opens on either; the
`speech.*` and `transcript.final` events with role `bot` count as the AUT's activity; `tool.*` are kept on the
transport (no report field for them yet); any `call.ended` reads as the AUT ending the call, as in B, except
`user_ended` (our own hangup), and `rawReason` becomes the disconnect reason. Item 5 is covered by the driver
(`--system single`) and the isolated env (`MAX_CONCURRENT_SESSIONS=100`). As written before the change:

1. **`call.started`** (`src/protocols/custom.py:58-102`):
   - read the top-level `platformSessionId` and `sampleRate`, and handle `call.session`. A reads `callId` and
     `config.audioFormat.sampleRate`;
   - without `callId`, the audio uploader never opens (`src/transport/custom_websocket.py:215-219`,
     `src/audio/sender.py:259`).
2. **Event names** (`custom.py:24-31, 110-119`):
   - `transcript.final`, `speech.started` / `speech.stopped`, and `role: "bot"`. A expects `final.transcript`,
     `speech.state` and `agent`;
   - `tool.*` and `speech.interrupted` are ignored.
3. **`call.ended`** (`custom.py:125-153`): map B's reasons and read `rawReason`. Today `user_ended` (our own hangup)
   counts as the AUT hanging up.
4. **SDK and Python (still open):**
   - `livekit-agents` is unpinned (`requirements.txt`), so the image gets whatever is newest at build time: the
     2026-11-21 build resolved **1.8.13 on Python 3.12**. B is 1.8.11 on 3.13. Pin A to B's versions;
   - after the upgrade, re-record the forkserver's preload list (`tools/record_preload.py`;
     `src/runtime/preload_modules.txt`, about 3,300 modules). A failed preload import is skipped silently, and a call
     then pays the import on its own loop (about 2 s).
5. **Harness:**
   - `MAX_CONCURRENT_SESSIONS` defaults to 5, maximum 100 (`src/config/settings.py:41`);
   - at capacity A answers 503 with `Retry-After: 30`; while draining, 503 with 60 (`src/controllers/simulation.py:65-78`);
   - the fake callback takes the report POST and `POST {url}/audio` (5 consecutive failures stop the stream);
   - requests are authorised with `Bearer COMMON_ENCRYPTION_KEY`.

### SHOULD (parity of behaviour and work per call), all still open
- **Gaps on A's outgoing line (seen in the first isolated run):** A writes silence only after its line has been quiet
  for 300 ms (`QUIET_AFTER_SECONDS`, `src/transport/base.py:49`), so every shorter pause in the persona's audio
  (between TTS chunks, sentences, turns) is a hole of up to 300 ms with no frames. B sends continuous 20 ms frames.
  Whether an AUT hears it depends on its jitter buffer: check with the saved received audio (Phase A, item 2) before
  calling it the stutter.
- **Max-duration clock** starts after `session.start`, not at audibility (`src/core/session.py:283-288`).
- **AUT-never-audible timeout** counts from runner start and is fixed at 90 s (`src/core/helpers.py:43`,
  `watchdog.py:37-44`).
- **End-of-call report:**
  - it has no transcript, no tool calls, no `integrationType` and no `artifact`, and uses `endReason` / `completedAt`
    (`src/core/result.py:60-82`);
  - build B's report.
- **Recording:**
  - only websocket calls are recorded, as two 16 kHz PCM legs posted to the control plane, with no mix and no MP3
    (`src/audio/recorder.py`);
  - match B or record in neither.
- **Smaller items:**
  - turn text is logged at INFO;
  - frames are 20 ms (B uses 40 ms);
  - endpointing is 2.0 s on websocket, the same as B.
- **Silence-during-monologue bug** is also in A (`session.py:373-376`, `custom_websocket.py:156-158`,
  `watchdog.py:46-57`). Fix it in both or in neither.

### New with livecall (test design)
- **Process per call, with a hard cap per replica:**
  - beyond the cap, A answers 503 (`src/runtime/pool.py:153-154`);
  - `IDLE_CALL_PROCESSES` defaults to 2. Calls beyond the idle processes fork during dispatch and then load the VAD:
    this is startup latency in the spike test. Each idle process costs about one call's memory. Set it deliberately.
- **Forkserver preload** (av, plugins, numpy, the recorded module list, TLS context, `gc.freeze()`); `/healthz` waits
  for it. **Measure memory as the whole process tree** (PSS), not the main PID.
- **Supervision:**
  - a call that overruns `max_duration` plus a grace period gets SIGTERM, then SIGKILL;
  - a call whose process dies before it reports is reported failed (`pool.died`);
  - count both as failures.
- **Loop monitor, always on, with no flag** (`child.py:67`, `app.py:39`):
  - it dumps stacks with `faulthandler` on stalls;
  - known segfault: A's untracked `docs/known-issues/loop-monitor-segfault.md`. An earlier load test lost 13 of 27
    workers;
  - under CPU pressure it can turn a stall into a failed call. **Decide before testing:** patch it off for the run, or
    keep it and report it;
  - it writes logs only, with no Prometheus endpoint.
- **Listen endpoint** (`POST /simulations/{id}/listen`): small idle cost (a tap per call, a lookup per frame). Leave
  it unused; B has no equivalent.
- **Drain:** `drain_timeout_seconds` 900, compose `stop_grace_period: 16m`. Plan replica restarts between runs.
- **A has its own harness** (`tools/procpool/bench.py`, `tools/loadtest/`). Useful as a cross-check, but it does not
  speak B's vocabulary.

### NICE TO HAVE
- Metrics for A: add Prometheus, or use cAdvisor or `tools/procpool/bench.py`'s process-tree sampling.
- Keep unknown standard events in a raw list (today `custom.py` drops them).
- Vapi parity, only if Vapi is ever compared.

### Differences to report, not fix (they are the architectures)
- A's websocket path has no SFU, Redis, Opus or 48 kHz hops (`custom_websocket.py` builds no RoomIO). B has two SFU
  hops (nva ↔ bridge).
- A has HTTP dispatch with 503 backpressure and idempotency, and `/healthz` reports `inFlight` / `capacity`. B relies
  on LiveKit dispatch and worker load.
- **Process per call in A** (crash isolation; about one call's memory per process, plus idle processes) against B's
  three job processes per call across three workers.
- Livecall lacks `dev`'s Smallest AI, Murf and custom tone. This does not matter with the mocks (OpenAI path only).

---

## 10. Decisions (2026-11-21)

- **Single service to test: `feat/livecall`** (process per call) in netra-voice-agent. It is the real one; the
  single-process `dev` code is not tested. Section 9 is re-checked against `feat/livecall`.
- **The report lives in this repo** as Markdown, updated as tests run. A final artifact is made only when the tests are
  declared done.
- **This repo is committed** (`main`, local).
- **Single-service parity work (2026-11-21):** add nva's end-of-call report format (transcript, messages, tool calls),
  Prometheus metrics (`PROMETHEUS_PORT`), and pin livekit-agents 1.8.11 on Python 3.13, on netra-voice-agent
  `loadlab`. The old backend worktree (`../combat-ai-core-single`, branch `loadlab-single-service`) is changed to
  accept that report, for UI runs. Not doing: continuous silence frames (the ~300 ms gaps stay, measured but not
  fixed) and the loop-monitor switch (stalls seen only during the 40-call start burst, no crashes).

- **Branches:** the subsystems' `loadlab` has the events refactor and `PROMETHEUS_PORT` on latest `develop`;
  netra-voice-agent's `loadlab` is `feat/livecall`. Single-service runs use the backend branch
  `loadlab-single-service` (its dispatch contract is the one `feat/livecall` serves; live listen is optional). See
  section 4.

## 11. Open questions

1. **Single-service runs:** through `loadlab-single-service` (separate database, results in a UI) or the driver
   directly (results in files)?
2. **Give this repo a remote?**
3. **Lower `VOICE_SIM_RUN_CONCURRENCY`** to about 8 for laptop runs?
4. **The backend you run** is your `develop` checkout with local changes, not `loadlab-multi-service`. They are the
   same commit (`08bcfc94`), so subsystems runs can use it as is; move both to the latest `develop` (5 commits, needs
   `npm run migration:run:all`) only if wanted.
