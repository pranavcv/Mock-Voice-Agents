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
| Repo | `../netra-voice-agent` | `../netra-voice-subsystems` |
| Shape | One HTTP worker (`POST /simulations`). It runs the whole call: persona pipeline (STT, LLM, TTS) and the connection to the agent under test (AUT) | Three LiveKit agent workers in one **LiveKit room per call**: `netra-voice-agent` (nva, the persona), `netra-bridge` (connects the AUT), `netra-recorder` (stereo MP3 to S3) |
| Calls per process | Several calls share one Python process (`max_concurrent_sessions`, default 5). An earlier load test found a ceiling of about 1.6 cores per process (`netra-voice-agent/docs/scaling/`) | One OS process per call, per service: 3 processes per call |
| Extra infrastructure | None for websocket agents | A LiveKit server, Redis (per-run config), S3 (recordings) |
| Dispatched by | The backend at commit `6622ffc2` and earlier (`VOICE_SIM_WORKER_BASE_URL`) | The current backend (removed the single-service path in `677ee660`) |

Why this matters: a friend's earlier load test of the single service "worked" but the **audio stuttered**. The
single service's own scaling notes explain a likely cause: when the shared event loop is starved, the persona drops
audio. Audio quality under load is a first-class metric here, not an afterthought.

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
| Load driver | `loadlab drive` | Plays the backend (room, Redis, dispatch). Closed-loop concurrency steps or a spike. Built-in report and LiveKit-webhook sink. Writes `calls.jsonl`, `calls.csv` and `summary.json`. |
| Verifier | `loadlab verify` | Joins a run with the mock's records and S3 recordings: response times, gaps, recordings present, size check, both channels audible. |
| Mock self-test | `loadlab bench` | N fake bridges against the mock AUT, to check the mock is not the bottleneck. |
| Local stack | `scripts/local-stack.sh up/down/status/logs` | Runs everything a local backend needs (see section 3). |
| Deploy files | `deploy/` | Compose for mocks behind Caddy, observability (Prometheus, Grafana, Netdata, cAdvisor), node agents; `livekit-local.yaml`; the Grafana dashboard (`deploy/grafana/dashboard.py` generates it); Netdata process groups. |
| Tests | `uv run pytest` | 63 tests, including contract tests that validate every mock event against the bridge's own models (the bridge is a path dev-dependency on `../netra-voice-subsystems/netra-bridge`). |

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

## 4. Branches (created, not checked out, not pushed)

| Repo | Branch | Base | Purpose |
| --- | --- | --- | --- |
| combat-ai-core | `loadlab-multi-service` | `develop` `08bcfc94` | Backend for the subsystems runs |
| combat-ai-core | `loadlab-single-service` | `6622ffc2` (parent of `677ee660`, which removed the worker path) | Backend that dispatches to the single service. About two weeks older; **needs its own database** (schema differs) |
| netra-voice-subsystems | `loadlab` | `develop` `7faf2ac` ("Optimize cpu usage for netra-voice-agent (#11)") | Changes to the subsystems for the tests |
| netra-voice-agent | `loadlab` | `origin/dev` `213577b` (with Smallest AI; **without** `feat/add-murf-ai`). Upstream tracking removed | Parity changes to the single service |

Also in netra-voice-subsystems: branch `feat/prometheus-port` (commit `09ab432`, in the worktree
`.claude/worktrees/agent-a7dad90c088b3838c`). It adds an optional `PROMETHEUS_PORT` to all three services (livekit-agents
job count, worker load against the 0.7 admission threshold, process start time). `make check` passes; not pushed.
An empty leftover branch `worktree-agent-a7dad90c088b3838c` can be deleted.

The events refactor (36 files: the standard AUT event vocabulary, `docs/websocket-protocol.md`, the new
`netra-bridge/src/bridge/events/*` modules and tests) is **staged but not committed** on branch
`feat/standard-events` in netra-voice-subsystems (created from `develop` `7faf2ac`; that is the checked-out
branch). `make check` passes on it. `CHANGELOG.md` was repaired after a conflicted `git stash pop`. `stash@{0}` is
the same work as a backup: drop it after committing. The loadlab contract tests import the bridge from that working
tree.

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
6. **Single service, from its own docs:** a starved event loop drops persona audio. That is the suspected source of
   the stutter seen before.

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
**Isolated Docker environment, the same for both systems, run one after the other:**
- one compose project per system;
- the system under test pinned to fixed cores (e.g. 0-5) with a memory limit;
- mocks, LiveKit, Redis, MinIO and monitoring on the other cores;
- LiveKit's CPU counted as part of the subsystems' cost.

Same corpus, mocks, scenarios and call length for both.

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

From a read-only comparison on 2026-11-20 of `netra-voice-agent` (as checked out on `feat/add-murf-ai`; the
`loadlab` branch is `origin/dev`, the same apart from Murf) against the subsystems. "A" is the single service, "B"
the subsystems.

**First decision: which A to test.**
- The code on `dev` / `feat/add-murf-ai` is **one process, with calls as asyncio tasks** (`MAX_CONCURRENT_SESSIONS`
  default 5, 503 at capacity).
- Branch **`feat/livecall`** (commit `609be1f`) has a **process-per-call** runtime: forkserver, preloaded modules,
  `idle_call_processes=2`, a loop monitor. A's untracked `docs/` describe that branch.

These are different architectures; pick deliberately, or test both.

**The verdict:** the mock AUT connects, streams audio both ways and hangs up against A. But A speaks an older event
vocabulary, and A's older livekit-agents gets no audio from the fake TTS. So today a fair run is not possible.

### MUST (to make the test possible and fair)
1. **`call.started`** (`src/protocols/custom.py:58-102`): read top-level `platformSessionId` (A reads only `callId`)
   and top-level `sampleRate` (A reads `config.audioFormat.sampleRate`); handle `call.session`.
   - Without `callId`, A never opens its audio uploader (`src/transport/custom_websocket.py:215-217`). It reports no
     audio and no `platformSessionId`, and does less work per call than B.
2. **Event names** (`custom.py:22-31, 107-119`): `transcript.final` and `speech.started` / `speech.stopped` with
   `role: "bot"`. A expects `final.transcript`, `speech.state` and `role: "agent"`. `tool.call`, `tool.result` and
   `speech.interrupted` are ignored today.
3. **`call.ended`** (`custom.py:125-153`): map B's reasons (`aut_ended`, `user_ended`, `max_duration`,
   `silence_timeout`, `transferred`, `aut_error`, `transport_closed`, `unknown`) and read `rawReason`. Today
   `user_ended` (our own hangup echoed back) is counted as the AUT hanging up.
4. **SDK version:** A runs livekit-agents **1.6.10** and Python 3.12 (unpinned `requirements.txt`); B runs 1.8.11 and
   Python 3.13. A's OpenAI TTS always uses SSE and decodes as `audio/{response_format}`; B picks the decoder by
   Content-Type. Move A to 1.8.11 and 3.13. Otherwise the comparison mixes SDK differences into architecture
   differences.
5. **Harness:**
   - raise `MAX_CONCURRENT_SESSIONS` and handle 503 + `Retry-After` in the driver;
   - the fake callback must accept A's report POST **and** its streamed audio (`POST {callback.url}/audio`,
     ~32 KB/s per leg; 5 failures stop the stream);
   - the dispatch carries `pipeline.*.encryptedApiKey` and is authorized with `Bearer COMMON_ENCRYPTION_KEY`.

### SHOULD (parity of behaviour and work per call)
- **Max-duration clock:** A starts it at session start (`src/core/session.py:265-275`); B at the bridge's audio
  track. Start it at audibility in A (B's docs say "first audio", and its code is slightly earlier).
- **AUT-never-audible timeout:** in A it is counted from runner start and fixed at 90 s; make it count from connect
  and be configurable, like B.
- **End-of-call report:** A sends no transcript at all, uses `endReason` / `completedAt`, and lacks `integrationType`
  / `artifact`. Build B's report (the AUT's transcript if a bot line arrived, else its own; tool calls; size bound;
  30 s retry budget). It costs CPU and memory that B already pays.
- **Recording:** A posts two raw PCM legs to the control plane (no mixing, no MP3) and only for websocket calls. B
  streams 16 kHz stereo MP3 to S3 for every call. Either match B or record in neither for the test.
- **Smaller items:**
  - log turn text at DEBUG (A logs it at INFO, which matters under load);
  - 40 ms noise frames like B;
  - same endpointing default (A uses 3.0 s for Vapi; websocket is 2.0 s in both).
- **The silence-during-monologue bug exists in A too** (`session.py:360-377`, `watchdog.py:46-57`). Fix it in both
  or neither.

### NICE TO HAVE
- Metrics on both: B's `PROMETHEUS_PORT` branch, and an equivalent or the `feat/livecall` loop monitor in A. Note
  its known segfault on stack dumps.
- Keep unknown standard events in a raw list for debugging.
- Vapi parity (48 kHz, `clientMessages`, end-call through the control URL), only if Vapi is ever compared.

### Differences to report, not fix (they are the architectures)
- A's websocket path has **no LiveKit SFU, no Redis, no Opus or 48 kHz hops**; B has two SFU hops (nva ↔ bridge).
- A has HTTP dispatch with backpressure (503) and idempotency, and `/healthz` with capacity. B relies on LiveKit
  dispatch and the workers' load.
- A paces incoming AUT audio and fills silence on its outgoing line.
- A has extra providers (Smallest, Murf) and a `custom` personality.

---

## 10. Decisions (2026-11-21)

- **Single service to test: `feat/livecall`** (process per call) in netra-voice-agent. It is the real one; the
  single-process `dev` code is not tested. Section 9's gap list was written against `dev` and must be re-checked on
  `feat/livecall`.
- **The report lives in this repo** as Markdown, updated as tests run. A final artifact is made only when the tests are
  declared done.
- **This repo is committed** (`main`, local).

### Branch state (checked 2026-11-21, against remote refs as last fetched; `git fetch` needs credentials here)

- **netra-voice-agent `feat/livecall`** (`609be1f`, local only, not pushed): one commit on top of four commits that are
  already on `dev` under other hashes (via `fix/custom-personality`). Compared with `origin/dev` it lacks Smallest AI
  (`213577b`) and the custom-tone fix (`c498cf5`). Merging `dev` into it conflicts (`AGENTS.md` and source files).
  Its `POST /simulations` contract is the same as before; it adds `POST /simulations/{id}/listen` (optional).
  The `loadlab` branch there is still `origin/dev` and does not contain `feat/livecall`.
- **combat-ai-core `feat/livecall`** (`e01b48ff`, local only): the backend side of live listen (Netra-owned listen
  rooms), on top of a feature branch, so it carries 18 unrelated commits not on `develop`. It still dispatches to the
  single service. Its voice-simulation code differs from `loadlab-single-service` in 9 files (live listen; no `custom`
  personality).
- **combat-ai-core `loadlab-multi-service`** = `develop` `08bcfc94`; **`loadlab-single-service`** = `6622ffc2`. Both fine.
- **netra-voice-subsystems `loadlab`** = `develop` `7faf2ac`. It does **not** contain the standard-events refactor
  (staged, uncommitted, on `feat/standard-events`) or `feat/prometheus-port`. The mock AUT speaks the new event
  vocabulary, so the tested subsystems need that refactor. `stash@{0}` is an older subset of the staged work.

## 11. Open questions

1. **Single-service runs:** through `loadlab-single-service` (separate database, results in a UI) or the driver
   directly (results in files)?
2. **Commit the subsystems' events refactor** (staged on `feat/standard-events`, needs a ticket number) and bring it
   and `feat/prometheus-port` into the subsystems' `loadlab` branch, so the tested code is a known commit?
3. **netra-voice-agent `loadlab` branch:** recreate it from `feat/livecall` (it has no commits of its own), and decide
   whether to bring in `dev`'s Smallest AI and custom-tone commits (conflicts).
4. **Backend for single-service runs:** `loadlab-single-service`, or combat-ai-core `feat/livecall` (live listen, but
   18 unrelated commits)?
5. **Give this repo a remote?**
6. **Lower `VOICE_SIM_RUN_CONCURRENCY`** to about 8 for laptop runs?
7. **The workers running now are from before the 2026-11-20 pull** of netra-voice-subsystems. That pull brought
   "Optimize cpu usage for netra-voice-agent (#11)", "Attempt to reduce cpu utilization of recorder (#10)" and
   "Reduce audio stuttering warnings ... (#8)". Restart them before measuring: `scripts/local-stack.sh restart`. The
   `loadlab` branch already includes those commits.
