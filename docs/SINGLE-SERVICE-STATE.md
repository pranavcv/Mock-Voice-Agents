# The single service and its backend: state, contents, and how they differ from netra-voice-subsystems

As of 2026-11-23. Context for starting new work on the voice simulation runtime the team chose: the single service
(`netra-voice-agent`) with the queue runtime in the backend (`combat-ai-core`). For why it was chosen, see
[REPORT.md](REPORT.md); for how the new build was tested, see [QUEUE-RUNTIME.md](QUEUE-RUNTIME.md).

---

## 1. Where everything is

| Repo | Branch to work on | Checkout | Head | Base | Pushed |
|---|---|---|---|---|---|
| netra-voice-agent (worker) | `feat/queue-runtime` | `../netra-voice-agent` (checked out there) | `f84d7d1` | `origin/dev` @ `6a45489` (has Murf, Smallest AI) | no |
| combat-ai-core (backend) | `feat/voice-sim-queue` | `../combat-ai-core` (checked out there) | `262ff160` | `origin/develop` @ `c25abca9` | no |
| netra-voice-loadlab | `queue-runtime` | main checkout | (this doc) | `main` | no |

Bases are as of the last fetch (2026-11-22). Fetch and rebase before opening PRs.

**Branches you do not build on**

- netra-voice-agent `loadlab`: the load-test version. All of its commits are inside `feat/queue-runtime`. Its
  checkout (`../netra-voice-agent`) is the only place the worker's `docs/` exists, because that repo
  git-ignores `docs/`.
- combat-ai-core `develop`: reset to `origin/develop`. Its local commits moved to `feat/voice-sim-queue`.
  - The LOCAL ONLY dev edits are now `stash@{0}` in `../combat-ai-core`.
  - The old `develop` is kept as `backup/develop-before-cleanup`.
- combat-ai-core `loadlab-single-service`: the old HTTP dispatch to the worker, with its own LOCAL ONLY commit;
  obsolete. `loadlab-multi-service` is upstream with nothing added.
- netra-voice-subsystems `loadlab`: the three services with parity fixes. Only needed to run the old path
  (`VOICE_SIM_RUNTIME=livekit`).

**Local-only things to keep out of commits**

- The worktrees are gone (2026-11-23): both branches are checked out in the main folders.
- The LOCAL ONLY dev edits (SSRF check off, licence guard off, action logs on) are `stash@{0}` in
  `../combat-ai-core`. To run locally: `git stash apply stash@{0}`, then `git checkout -- <the three files>`
  before committing.
- `../combat-ai-core/.env` gained `LISTEN_LIVEKIT_URL/_API_KEY/_API_SECRET`, pointing at the load lab's
  isolated LiveKit (`ws://172.30.0.10:7880`, devkey).
- `../combat-ai-core/.env.bak-loadlab`: a backup of your `.env` from before the load test. It is untracked but
  **not ignored**, so a `git add .` would commit it.
- `scripts/backend_listen.ts` (load-lab): the helper that calls the backend's listen service directly for tests.

---

## 2. The system as it is now

```
 UI / MCP ──trigger──▶ backend (combat-ai-core, feat/voice-sim-queue)
                         │ VoiceSimRunService.trigger: resolve scenarios, create run + items
                         │ voice-sim-dispatch-queue (Bull)  ──▶ VoiceSimDispatchWorker
                         │      VOICE_SIM_RUNTIME=queue (default):
                         │        buildWorkerJob → BullMQ `voice-sim-calls` (jobId = item)
                         │        + timeout check (voice-sim-timeout-queue) that follows the job
                         ▼
                 Redis ─ voice-sim-calls (BullMQ) ─────────────┐
                       ─ voice:call:{item} (pub/sub commands) ─┤
                                                               ▼
 worker pod (netra-voice-agent, feat/queue-runtime): main process = BullMQ consumer + command subscriber
     └─ one OS process per call (forked from a preloaded fork server)
          ├─ persona: LiveKit AgentSession (STT, LLM, TTS, VAD), noise, watchdogs
          ├─ transport to the agent under test: custom websocket | Vapi websocket | customer's LiveKit room
          ├─ EventLog: the bridge's standard events ──▶ report.artifact.events, listen room "events"
          ├─ S3Recording: stereo WAV, multipart, during the call ──▶ s3://{bucket}/voice-audio/{org}/{proj}/{item}.wav
          ├─ LiveListen (only after listen.start) ──▶ Netra LiveKit room listen-{item}
          └─ end-of-call report ──HTTP──▶ POST /voice-simulation/callback/end-of-call
                                              │ post-processing queue: trace (NvaTracePublisher), apply result,
                                              │ recording job ──▶ VoiceSimRecordingWorker: WAV → session MP3,
                                              │                   denoised MP3, turn split
                                              ▼ evaluation (10-minute voice fallback, unchanged)
```

---

## 3. netra-voice-agent (`feat/queue-runtime`)

### 3.1 Status

- Built and tested end to end with the mocks.
  - 702 unit and integration tests pass. The real-Redis queue tests run when `TEST_REDIS_URL` is set; the
    real-S3 test needs `TEST_S3_BUCKET`.
  - Every end-to-end test and failure drill passed (QUEUE-RUNTIME.md §2).
- Real agents: one real Vapi call (Marlo) passed through the queue. A real LiveKit-agent call through the queue
  is not yet done; the LiveKit transport itself was verified with real agents during the load test.
- One pod was tested. Pub/sub and the queue are designed for many.
- Image: `Dockerfile` with `tini`, one uvicorn worker, `HEALTHCHECK /healthz`. CI only builds images; it runs no
  tests.

### 3.2 What changed on this branch

The `loadlab` commits come first (`45fb3f4` … `9ba67f5`):

- process per call;
- the standard websocket vocabulary;
- livekit-agents 1.8.11 on Python 3.13;
- Prometheus metrics;
- nva's end-of-call report;
- recording for every agent type;
- settings and Vapi parity with the three services;
- LiveKit event mapping and join order;
- no DTX on the persona track.

Then the production commits:

| Commit | What |
|---|---|
| `395f599` | Murf adapter and Smallest AI plugin in the fork server's preload |
| `1838007` | **Queue consumer** replaces `POST /simulations`; retry/report rules; drain fix; drain 3900 s |
| `8f0da1b` | **Live listen over Redis pub/sub**; HTTP listen endpoint and worker bearer removed |
| `0f72c99` | **Standard events** (the bridge's `events/` package and its tests); silence and join-timer fixes |
| `c2ea159` | **S3 WAV recording** during the call |
| `f84d7d1` | No call-started callback (the backend reads the job state) |

### 3.3 Layout

| Path | Lines | Holds |
|---|---|---|
| `src/app.py` | 68 | FastAPI app. Its lifespan opens clients, the pool, metrics, the command subscriber and the queue consumer, then drains |
| `src/runtime/jobs.py` | 173 | **BullMQ consumer** (`CallConsumer`): parse job → `pool.start` → wait for the outcome → complete / raise for retry / report on last attempt; `report_dead`, `report_rejected` |
| `src/runtime/commands.py` | 127 | **Redis pub/sub** `voice:call:*`: `listen.start` → `pool.listen`. Unknown commands are ignored |
| `src/runtime/pool.py` | 298 | Call processes: warm idle set, outcome future per call, overrun kill (limit + 60 s, then SIGTERM, SIGKILL after 15 s), drain |
| `src/runtime/child.py` | 118 | The call process: warm the VAD, take one job, `SimulationRunner.run_and_report()`, send `reported`, serve listen requests |
| `src/runtime/preload.py`, `preload_modules.txt` | | What the fork server imports once (test `test_preload` keeps the list complete and checks for one thread) |
| `src/core/session.py` | 690 | `SimulationRunner`: build transport and session, connect, converse, watchdogs, teardown, result, report. Emits the `bridge.*` events |
| `src/core/watchdog.py` | 80 | Silence watchdog: join timeout from connect; no silence while either side speaks; persona opener |
| `src/core/report.py` | 363 | nva-format end-of-call report: transcript from the agent's events or our own, `artifact.events`, 6 MB bound |
| `src/core/pipeline.py`, `providers.py`, `persona.py`, `helpers.py`, `enums.py`, `result.py` | | AgentSession build, provider plugins (OpenAI, Deepgram, Cartesia, ElevenLabs, Google, Murf, Smallest AI), persona prompt, end reasons and who ended |
| `src/transport/` | | `base.py` (Transport, taps, `_observe`), `custom_websocket.py`, `vapi_transport.py`, `livekit_transport.py` + `livekit_room.py` + `livekit_events.py`, `audio_io.py` (socket audio in/out, noisy mic), `live_listen.py` |
| `src/events/` | ~1.4k | **The bridge's event vocabulary**, ported as is. `standard.py` (STANDARD_PAYLOADS), mappers `vapi.py`, `livekit.py`, `websocket.py`, `base.py`, `aut.py` (AutEvent, parse helpers), `log.py` (EventLog: envelope, 5000 cap, listeners) |
| `src/audio/` | | `recorder.py` (gapless leg timeline), `s3_recorder.py` (**stereo WAV to S3**), `sender.py` (legacy chunk upload + `recorder_for` factory), `noise.py`, `dsp.py`, `live.py` |
| `src/config/` | | Payload parsing (`SimulationConfig`, `Recording`, `attempt`), `settings.py` (env), validators. Pure: no LiveKit |
| `src/protocols/` | | Wire protocols: `vapi.py` (call creation, client messages, end reasons), `custom.py` (websocket vocabulary) |
| `src/utils/` | | `callback.py` (report POST, 30 s retry budget), `metrics.py`, `loop_monitor.py`, `clients.py`, `crypto.py`, `logging.py` |
| `src/controllers/` | | `health.py` only (`/healthz`) |
| `tests/` | 41 files | Pure suites are fast; the full suite takes ~15–25 s |

### 3.4 How a job is handled

- **The call reports** (any outcome, including agent errors, an exhausted provider key, silence):
  - the job completes with `{endedReason, attempt}`;
  - it is never re-run.
- **The job is not a valid call** (`ConfigError`/`ValueError` on parse):
  - a failed report goes to the job's callback if it has one;
  - `UnrecoverableError`, so no retry.
- **The process dies before reporting**:
  - not the last attempt: `CallProcessDied`, and BullMQ retries with the backend's backoff;
  - the last attempt: `report_dead` posts the failure, then raises.
- **The pod is draining**: `moveToDelayed(+1 s)` + `DelayedError`, so the job goes back without spending an
  attempt.
- **The pod dies**: the lock (30 s) lapses and the stalled check (30 s) re-queues the job once
  (`maxStalledCount 1`). After that the job fails, and the backend's backstop fails the item.
- **Attempt number**: `job.attemptsStarted` (counts restarts after a stall too) is passed into the payload as
  `attempt`.

### 3.5 Configuration (env)

| Var | Default | Meaning |
|---|---|---|
| `COMMON_ENCRYPTION_KEY` | required | Decrypts the job's provider keys and call-setup secrets (same as the backend's provider-config key) |
| `REDIS_URL` | `redis://localhost:6379` | The backend's Redis, **database 0** (the backend's BullMQ ignores `REDIS_DB`) |
| `QUEUE_NAME` | `voice-sim-calls` | |
| `WORKER_CONCURRENCY` | 5 | Calls per pod. Size from CPU: load test ~28 per 6 vCPU with headroom (mocks) |
| `IDLE_CALL_PROCESSES` | 2 | Warm processes |
| `DRAIN_TIMEOUT_SECONDS` | 3900 | Must stay below the pod's grace period (compose: 66 m) |
| `FIRST_TURN_WAIT_SECONDS` | 8 | Persona opens if the agent stays silent this long |
| `PROMETHEUS_PORT` | unset | Metrics on their own port |
| `LOG_LEVEL` | INFO | |
| AWS chain (`AWS_ACCESS_KEY_ID`, …), `AWS_ENDPOINT_URL_S3` | | S3 for the WAV; the endpoint is for MinIO locally. Bucket and key come in the job |

### 3.6 Contracts

- **In: the job.** `WorkerCallJob` in the backend's `worker-dispatch.contract.ts` is parsed by
  `SimulationConfig.parse`. Fields:
  - `testRunItemId`, `callSetup` (vapi | livekit | websocket, encrypted secrets);
  - `scenario`, `persona`, `limits`, `backgroundNoise?`;
  - `pipeline{stt,llm,tts:{provider,model?,encryptedApiKey,baseUrl?,voice?}}`;
  - `callback{url,token}`, `recording?{bucket,key}`, `attempt` (added by the worker).
- **In: commands.** Redis `voice:call:{item}` carries `{"type":"listen.start","url","room","token"}`.
- **Out: the report.** nva's end-of-call report goes to `callback.url` with `Authorization: Bearer <token>`:
  - type, provider `nva`, status, `endedReason`, `endedBy`, `metrics`, `artifact{messages, transcript, events}`;
  - `integrationType`, `platformSessionId`, `audio`.
- **Out: the recording.** One WAV at `recording.key`.
- **Out: the listen room.** Tracks `persona` and `agent`; text topics `transcript` and `events`.

### 3.7 Metrics (`nva_single_*`)

| Kind | Metrics |
|---|---|
| Gauges | `calls_in_flight`, `capacity`, `idle_processes` |
| Job counters | `jobs_started`, `jobs_rejected{reason}`, `jobs_retried{reason}`, `jobs_failed_final` |
| Histograms | `spawn_seconds`, `call_duration_seconds`, `event_loop_stall_seconds{process}` |
| Other counters | `calls_ended{end_reason}`, `call_processes_died` |

### 3.8 Known issues

From `../netra-voice-agent/docs/known-issues` and `docs/scaling/known-issues`, still local only:

- **The loop monitor's stall dump can crash a call process (P2).** It now costs only that call, which is re-run.
- **Memory per call 54–156 MB (P2)**, plus a ~300 MB base. Idle processes cost the same.
- **A batch STT (OpenAI) runs a second VAD (P2).**
- **A listened call costs ~0.23 cores more (P3).**
- **The first LiveKit connect per process is slow (P3).**
- **The preload list can miss third-party lazy imports (P3).**
- **Downsampling cost on 32/48 kHz wires (P3).**
- **Single-call cost.** One call alone costs ~12 CPU-s per minute, against 5–6 under load. Cause not
  investigated.
- Fixed on this branch: drain shorter than the longest call, the idle-process leak on drain, `silence`
  mid-monologue, and the join timer counting from our start.

---

## 4. combat-ai-core (`feat/voice-sim-queue`)

### 4.1 Status

- Type check, lint and all voice-simulation specs (28) pass.
- Run locally against the worker and the mocks, plus one real Vapi call.
- Five commits on `origin/develop`:

| Commit | What |
|---|---|
| `05ce0840` | **Queue runtime** (dispatch, job builder, call queue, queue-aware timeout, WAV recording) |
| `2addc1dd` | **Live listen** (Netra LiveKit room + pub/sub command). Also registers the queue in the module: squash it with `05ce0840` or build the two together |
| `3a2248c3` | Turn text from Netra-built (nva) traces (field map); moved from local `develop` |
| `fd43ee84` | MCP `netra_create_voice_agent` tool; moved from local `develop` |
| `262ff160` | SkipAudit(RUNTIME) on the LiveKit webhook and the end-of-call callback; moved from local `develop` |

### 4.2 The voice-simulation module, now

Unchanged from develop, shared by both runtimes:

- `VoiceSimRunService`: trigger, `applyCallback`, `failIfUnfinished`, `markItemFailed`. It now also closes the
  listen room.
- `VoiceSimEocController` (`POST /voice-simulation/callback/end-of-call`, `NvaEndOfCallDto`, HMAC callback
  token).
- `NvaEocProcessingService` with `VoiceSimPostProcessingWorker`, and `NvaTracePublisher`.
- `VoiceSimQueueService`: the Bull queues dispatch, timeout, post-processing, recording, aut-trace-deadline and
  room-finished-check.
- Personas and options.

New or changed for the queue runtime:

| File | Role |
|---|---|
| `services/voice-sim-call-queue.service.ts` | BullMQ producer for `voice-sim-calls` (`@nestjs/bullmq`). `enqueue` (jobId = item, `attempts`, exponential 5 s, `removeOnComplete {age: 3600}`, `removeOnFail 1000`), `inspect` (state, `processedOn`, `finishedOn`, `failedReason`), `removeWaiting`, global concurrency on init, `runtime()` |
| `services/voice-sim-dispatch-payload.builder.ts` | `buildWorkerJob()`: the same persona, limits, stages and call setup as the LiveKit payload, as one `WorkerCallJob`. Callback = `{API_BASE_URL}/voice-simulation/callback/end-of-call`. Recording target from `AudioStorageService.callRecordingTarget` |
| `workers/voice-sim-dispatch.worker.ts` | `VOICE_SIM_RUNTIME=queue` → `queueCall()`: build, enqueue, metadata `voice_runtime`/`voice_queued_at`, timeout message with `queue{maxDurationMs, graceMs, deadlineAt}`. `livekit` → the unchanged room dispatch |
| `workers/voice-sim-timeout.worker.ts` | `followQueuedCall()`: **waiting** → check again (every 5 min) until `deadlineAt`, then remove the job and fail the item; **active** → wait until `processedOn + max + grace`, then fail; **finished** → give the report its grace, then fail if none |
| `workers/voice-sim-recording.worker.ts` | WAV first: process mode → `StereoRecordingProcessor` (session MP3, denoised, turn split); copy mode → WAV converted straight to the agent session's MP3. Falls back to the recorder's MP3 (old path) |
| `telemetry/services/audio-storage.service.ts` | `callRecordingTarget` / `callRecordingWavKey`: `voice-audio/{org}/{project}/{item}.wav` in `VOICE_AUDIO_STORAGE_BUCKET` |
| `services/voice-sim-listen-room.service.ts` | `listen-{item}` in Netra's LiveKit (`LISTEN_LIVEKIT_*`): publish and hidden-listener tokens, delete. Ported from `feat/livecall` |
| `services/voice-sim-listen.service.ts`, `controllers/voice-sim-listen.controller.ts` | `POST /voice-simulation/test-run-items/:id/listen` (JWT, org, feature flag, `TEST_RUN_ITEMS_LIST`): open the room, **publish `listen.start`** on `voice:call:{id}`, answer at once with the listener grant |
| `interfaces/worker-dispatch.contract.ts` | `WorkerCallJob`, `WorkerPipeline*`, `WorkerCallback`, `WorkerRecording` |
| `constants/voice-sim.constants.ts` | `VOICE_SIM_CALL_QUEUE`, `VOICE_CALL_CHANNEL_PREFIX`, defaults, `VoiceSimRuntime` |
| `config/env.*` | `VOICE_SIM_RUNTIME` (queue), `VOICE_SIM_CALL_ATTEMPTS` (2), `VOICE_SIM_QUEUE_WAIT_MS` (6 h), `VOICE_SIM_GLOBAL_CONCURRENCY` (unset), `LISTEN_LIVEKIT_URL`/`_API_KEY`/`_API_SECRET` |

Specs added:

- `voice-sim-call-queue.service.spec.ts`;
- `voice-sim-timeout.worker.spec.ts`, which covers every backstop branch;
- `voice-sim-listen-room.service.spec.ts`.

Some suites need a 64-hex `COMMON_ENCRYPTION_KEY` in the environment just to import (pre-existing).

**Still LiveKit-runtime only, untouched:** `LivekitRoomDispatcher`, `LivekitRoomService`, `VoiceSimRunConfigStore`
(Redis `run:{id}:nva|bridge`), the LiveKit webhook, `VoiceSimRoomFinishedCheckWorker` and the aut-trace-deadline
worker. They can be deleted once the queue runtime has been live a while.

### 4.3 Things to know when changing it

- `voice-sim-calls` is **real BullMQ**; every other voice-sim queue goes through the `common/queue` Bull v4
  wrapper. Python cannot read Bull v4 queues.
- **Job data holds ciphertext and the callback token.** Never log it. It stays in Redis for an hour after
  completion, because the backstop reads `finishedOn`.
- **`NvaEndOfCallDto` strips unknown fields**, so `artifact.events` and `audio` are dropped when the report is
  stored. Add them to the DTO when something needs them.
- **The evaluation still waits for the 10-minute voice fallback.** Reports carry no per-turn timing, so "No
  turns to split" appears (finding #7).
- **Local run:** `scripts/backend.sh queue` (load-lab) starts `../combat-ai-core` (it must be on this branch) with
  `API_BASE_URL=http://host.docker.internal:3002`. Apply the LOCAL ONLY stash first.

---

## 5. How it differs from netra-voice-subsystems (the three services)

| | netra-voice-subsystems (develop / loadlab) | Single service (feat/queue-runtime) |
|---|---|---|
| Shape | 3 LiveKit agents per call in a room `test-run-{item}`: nva (persona), bridge (agent under test), recorder | 1 OS process per call doing all three; no room of our own |
| Dispatch | Backend creates the room and calls LiveKit `createDispatch` × 3 | Backend enqueues one BullMQ job; a worker pulls it |
| Capacity control | None of our own. livekit-agents' `load_threshold` 0.7; LiveKit refuses dispatch when workers look busy (lost 9 of 16 calls in 4-call bursts) | Queue: per-pod `WORKER_CONCURRENCY`, optional global cap. Calls wait, never refused |
| Retries | None. A refused or lost dispatch fails the item a minute later | Process or pod death → re-run (attempts). Call-reported failures are final |
| Config and secrets | Room metadata (public) + Redis `run:{id}:nva` / `run:{id}:bridge` (secrets) | Everything in the job (secrets still ciphertext) |
| Media path | Agent ↔ bridge ↔ LiveKit (Opus) ↔ nva; recorder subscribes | Agent ↔ the call's process, directly |
| LiveKit | Every call (3 connections), self-hosted or Cloud | Only for live listen (and the customer's own LiveKit agents) |
| Events | Bridge publishes the standard vocabulary on topic `bridge.event`; nva consumes it | Same vocabulary and mappers (ported), produced in-process; into the report and the listen room |
| Recording | Recorder: stereo MP3 64 kbps, S3 multipart during the call, `voice-audio/…/{item}.mp3` | Stereo WAV 16-bit, S3 multipart during the call, `…/{item}.wav`; the backend makes the MP3s |
| Live listen | None built in | `listen.start` over Redis pub/sub; Netra LiveKit room created on demand |
| How the backend learns the end | nva's end-of-call report + LiveKit webhooks (`participant_left`, `room_finished`) | The report + the job's state (backstop) |
| Agent platforms | websocket, Vapi, customer LiveKit | Same |
| Persona, providers, limits, noise, end reasons | nva | Same code lineage and behaviour (parity commits); Murf and Smallest AI added |
| Known bugs | Dispatch refusals and silent drops; recorder identity mismatch in the backend; nva publishes its telemetry streams to everyone; ~400 MiB of unused models; `silence` mid-monologue | `silence` fixed; the others do not apply |
| Cost on 3 cores (mocks) | Clean up to 10 calls; ~0.41 cores and ~180 MiB per call | Clean up to 40; ~0.095 cores and ~64 MiB per call |
| Metrics | livekit-agents' own (`lk_agents_*`) | `nva_single_*` (in flight, jobs, retries, deaths, stalls) |
| SDK | livekit-agents 1.8.11, Python 3.13 | Same |

---

## 6. What is not done (candidates for next work)

1. **Real LiveKit-agent call through the queue**, and a run with **two or more worker pods**.
2. **Load-lab driver: queue mode.** Driver mode still posts to `/simulations`, which no longer exists. It needs to
   enqueue jobs.
3. **PR prep:**
   - fetch and rebase both branches;
   - squash the two backend commits (or keep them together);
   - decide whether the worker repo should stop ignoring `docs/`;
   - update the worker README's old tool references (`tools/loadtest`, `tools/procpool` still post HTTP).
4. **Deployment:**
   - the worker needs `REDIS_URL` (database 0), S3 credentials and a grace period above 3900 s;
   - the backend needs `VOICE_SIM_RUNTIME`, `LISTEN_LIVEKIT_*` and `VOICE_AUDIO_STORAGE_BUCKET`;
   - scaling: KEDA on `voice-sim-calls` waiting + active counts, pods sized by CPU.
5. **Decisions:**
   - keep or delete the WAV after its MP3s exist (lifecycle rule);
   - whether to store `artifact.events` in the backend;
   - when to delete the LiveKit runtime.
6. **Shared, older issues:**
   - the 10-minute evaluation wait (no per-turn clips);
   - memory per call and the second VAD for batch STT.

## 7. Running it locally

```bash
# backend (../combat-ai-core on feat/voice-sim-queue, LOCAL ONLY stash applied) on :3002
scripts/backend.sh queue
# isolated env with the worker image built from ../netra-voice-agent (feat/queue-runtime), joined to the backend's Redis and MinIO
scripts/isolated.sh up single --backend
# one run, logged under out/iso/ and in the ledger
scripts/run_one.sh <label> single <dataset-id> <agent-id> "<agent name>" "<note>"
# worker tests
cd ../netra-voice-agent && TEST_REDIS_URL=redis://127.0.0.1:16379/14 .venv/bin/python -m pytest -q
# backend checks
cd ../combat-ai-core && npx tsc --noEmit -p tsconfig.json && npx jest src/voice-simulation
```

IDs used in tests:

- datasets: "loadlab mock 01" `64761b79-…`, 20 scenarios `6edb3dc9-…`;
- agents: "Iso mock agent (continuous, firehose)" `f1a36f92-…`, Marlo-vapi `fa9aa349-…`;
- default data source `fc17a23a-…`.

---

## 8. Update 2026-11-23: runtime switch tested, and what the single service still lacks

**Branches now:**

- backend `feat/voice-sim-queue` @ `33d08a98`: adds the runtime switch commit to the five above;
- worker `feat/queue-runtime` @ `5394cad`: adds the `.env.example` S3 settings;
- subsystems: you are on `feat/standard-events`; that repo is no longer worked on.

**One backend, two runtimes, switched by env only** (local, mock agent, through MCP):

| Run | Env | Result |
|---|---|---|
| `rt-queue-single-20261123-143619` | `VOICE_SIM_RUNTIME=queue`, single service `5394cad` | queued → completed (10 turns) → WAV → session and denoised MP3; item `voice_runtime=queue` |
| `rt-livekit-multi-20261123-144134` | `VOICE_SIM_RUNTIME=livekit`, three services `68ecbbe` (feat/standard-events) | dispatched into room `test-run-…` → completed (15 turns) → recorder MP3 processed; item `voice_runtime=livekit` |

**The LiveKit path is unchanged from `develop`.** These files are byte-identical to `develop`: the room
dispatcher, room service, webhook service, run-config store, room-finished check, post-processing and EOC
processing. The changes on that path are:

- the dispatch and timeout workers branch on the runtime;
- items get a `voice_runtime` tag;
- the recording worker tries the recorder's MP3 first (as on `develop`) and the WAV only when there is no MP3.

### What the single service lacks compared with the three services' develop

Call behaviour is at parity (the single service matches the parity-fixed three services, which include develop's
behaviour). The gaps are elsewhere:

| Gap | Three services (develop) | Single service | Effort |
|---|---|---|---|
| **Persona mic frame size** | 40 ms frames (#11: ~45% less mic CPU) | 20 ms (`transport/base.py FRAME_SECONDS`) | small; re-measure after |
| **CI gate** | lint, type check, unit, integration and container smoke tests before the ECR push | build and push only, no tests | small |
| **Tooling** | `uv` + `pyproject.toml`, `ruff`, `pyright` | `requirements.txt`, `pytest` only; no linter or type checker | medium |
| **Docs in the repo** | `docs/architecture.md`, `websocket-protocol.md`, `deploy.md` committed | `docs/` is git-ignored; known issues exist only on this laptop | small |
| **Dev deployment (combat-infra `k8s/netra-services/voice-agent/dev`)** | (not in combat-infra) | Set up for the old HTTP worker. It needs: `REDIS_URL` (backend Redis, db 0), `WORKER_CONCURRENCY`, S3 access to `VOICE_AUDIO_STORAGE_BUCKET` (IRSA role), `terminationGracePeriodSeconds` > 3900 (now 120), memory sized per call (~64 MiB + ~300 MiB base; now 2 Gi limit), scaling on the queue (KEDA) rather than CPU HPA, and no ingress (no inbound calls now) | medium |
| **Recorder diagnostics** | logs dropped mixer frames (#8) | the WAV writer pads gaps silently; no dropped-audio metric | small |
| **Real LiveKit-agent call through the queue, two pods, load-lab driver in queue mode** | n/a | not yet tested or built | small–medium |
| **Queue tests with Redis down** | n/a | `TEST_REDIS_URL` pointing at a stopped Redis hangs instead of failing | small |

Not gaps, because the single service does not need them:

- the recorder's MP3 encoding and CPU tweak (#10): the backend encodes;
- disabling local inference for the agent server (#7): the single service has its own fork server;
- `bridge.event` room publishing and participant outcome attributes: the events go into the report and the listen
  room, and the backend follows the job.
