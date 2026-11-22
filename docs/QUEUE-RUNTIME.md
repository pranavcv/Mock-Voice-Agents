# Single service, production build: queue runtime — build and test report

2026-11-22. Plan: the single service (netra-voice-agent) takes calls from a shared BullMQ queue, speaks the
three services' event vocabulary, and records each call to S3 during the call. Tested end to end through the
local backend with the realistic mock agent and mock providers, on the same pinned 3-core environment as the
load test. Every run is in `out/iso/` and in `out/iso/LEDGER.md` ("Queue runtime").

## 1. What was built

| Repo | Branch | Commits on top of its base |
|---|---|---|
| netra-voice-agent | `feat/queue-runtime` (worktree `../netra-voice-agent-queue`), rebased on `origin/dev` (keeps Murf, Smallest AI) | the `loadlab` parity work, then 6 new: queue consumer, pub/sub listen, standard events + fixes, S3 WAV recording, preload, drop status callback |
| combat-ai-core | `feat/voice-sim-queue` (worktree `../combat-ai-core-queue`), from `origin/develop`, no LOCAL ONLY commits | `05ce0840` queue runtime, `2addc1dd` live listen |
| netra-voice-loadlab | `queue-runtime` | `86d37a9` isolated-env wiring (`backend.sh queue`) |

`develop` was not touched. The three-service path stays behind `VOICE_SIM_RUNTIME=livekit`.

### How a call runs now

1. The backend validates the run and puts one job per item on `voice-sim-calls` (real BullMQ; jobId = the item, so
   a repeated trigger is no second call). The job holds the worker's whole config: persona, limits, pipeline
   (keys still ciphertext), call setup, the callback for the end-of-call report, and `recording: {bucket, key}`.
2. A worker pulls it when it has a free slot. `WORKER_CONCURRENCY` caps each pod; `VOICE_SIM_GLOBAL_CONCURRENCY`
   (optional) caps the whole cluster. No 503s, no requeue by the backend.
3. The call runs in its own process (unchanged). It maps everything the agent does into the bridge's standard
   events, streams a stereo WAV to S3 during the call, and posts nva's end-of-call report as before.
4. Outcomes:
   - the call reports (any outcome, including a provider or agent error) → the job completes, never re-run;
   - its process dies before reporting → the job fails and BullMQ re-runs it (`VOICE_SIM_CALL_ATTEMPTS`, default
     2); only the last attempt reports it failed;
   - the whole pod dies → the job's lock lapses, BullMQ's stalled check puts it back once;
   - a job that is not a valid call → failed report, no retry.
5. The backend's backstop follows the job, not the clock: waiting for a worker until `VOICE_SIM_QUEUE_WAIT_MS`
   (default 6 h; then the job is removed and the item failed), running from the job's `processedOn`, finished
   jobs given the grace for their report.
6. Live listen: the backend creates `listen-{item}` in Netra's LiveKit, publishes `listen.start` on Redis
   `voice:call:{item}`, and answers at once. Whichever pod holds the call joins, publishes both legs, the
   transcript (including what was said before) and the events. The room is deleted when the call ends.
7. Recording: the backend's existing stereo processor turns the WAV into the session MP3, the denoised MP3 and
   the turn split. No chunk upload, no assembly from raw legs.

### Capabilities brought over from the three services

- The bridge's full event vocabulary: its `events/` package and its 67 tests ported as they are. All 31 standard
  types plus `provider.raw`, for websocket, Vapi and LiveKit agents. The LiveKit transport now also reads the
  agent's state and attributes, DTMF and data packets. Events go into the report (`artifact.events`, bounded and
  trimmed first) and to the listen room; not to the backend, as decided.
- `bridge.connected`, `bridge.aut_audible` and `bridge.call_ended` from the worker (it is the bridge here).
- A recording for every agent type, in the recorder's layout (left the persona, right the agent).
- Fixed, not carried over: the `silence` ending mid-monologue (~5% of calls), and the agent-join timeout now counts
  from connecting. A drain race that leaked an idle call process (and hung the interpreter) is fixed. The drain
  now covers the longest call (3900 s).

## 2. Tests

### Unit and integration

| Suite | Result |
|---|---|
| netra-voice-agent `pytest` (with `TEST_REDIS_URL`) | **702 passed**, 1 skipped (real-S3 test, run separately) |
| real BullMQ (Python worker ↔ Node producer, real Redis) | passes: concurrency, global cap, retry on death, stall requeue, graceful close, duplicate jobId |
| real S3 (MinIO): 170 s multipart WAV, read back | passes |
| combat-ai-core voice-simulation specs | **28 passed** (new: timeout backstop, call queue, listen room); type check and lint clean |

### End to end through the backend (mock agent and providers)

| Test | Expected | Result | Run |
|---|---|---|---|
| 1 call | completes; report, trace, WAV, MP3s | completed (16 turns, 99 s); WAV stereo 16 kHz 98.7 s (multipart); session and denoised MP3 written from it | `qfill1-single-20261122-140647` |
| Live listen through the backend's real listen service | room, both tracks, transcript backlog, events; room gone at the end | grant in 118 ms; worker publishing 113 ms after the command; both tracks with continuous audio; 7 lines incl. backlog; 10 event types (`turn.metrics`, `agent.state`, `transcript.final`, …); room deleted when the call ended; call unaffected | `qlisten-single-20261122-141440` |
| Kill the call process mid-call | re-run as attempt 2, one report | died → re-run 5 s later → completed; 1 report | `qdrill-kill-call-20261122-141952` |
| Kill the worker container mid-call, restart | stalled job re-run, one report | re-run 60 s later (lock 30 s + stalled check 30 s) → completed; 1 report | `qdrill-kill-worker-20261122-142215` |
| Kill on both attempts | one failed report, no third run | failed: "the call's worker process stopped unexpectedly (signal SIGKILL)"; 1 report | `qdrill-exhaust-20261122-142552` |
| Agent down (a failure the call reports) | one failed report, no retry | failed: "could not connect to the agent"; 1 attempt, 1 report | `qdrill-aut-down-20261122-142705` |
| 20 calls at once | all complete, clean audio | 20/20; 1 frame late by 0.4 ms | `qburst20-single-20261122-142834` |
| 40 calls at once (2 × 20) | all complete, clean audio | 40/40; 3 frames late by ≤ 2.3 ms in 14 min of speech | `qburst40-single-20261122-143427` |
| 1 real Vapi call (Marlo-vapi, 'loadlab mock 01'; persona on mock models) | completes; Vapi transcript, recording | completed at its 2-minute limit (`max_duration`), 9 turns; Vapi call id recorded; 43 transcript lines from Vapi's own messages; WAV stereo 123.4 s with audio on both sides; session and denoised MP3 written; backend 22.4 / worker 16.3 CPU-s | `qvapi1-single-20261122-163226` |
| 20 calls, global cap 10 | never more than 10 in flight, all complete | max 10 in flight; the second ten started as slots freed; 20/20 | `qcap10-single-20261122-144107` |

No backstop fired falsely in any run.

### Against the load test (same machine, same mock, through the backend)

| 20 calls at once | Load test (chunk upload, HTTP dispatch) | Queue runtime (WAV to S3) |
|---|---|---|
| Completed | 20/20 | 20/20 |
| Backend CPU per call-minute | 9.5 CPU-s | **6.8 CPU-s** (7.7 at 40 calls) |
| Worker CPU per call-minute | 5.8 CPU-s | **4.3 CPU-s** (5.3 at 40 calls) |
| Call end → denoised MP3 | 3.5–6.4 min after a burst; ~10 min after 40 | **7–64 s** (median 31); 40 calls: 7–100 s (median 41) |

The old backend figure is if anything low: its audio backlog ran past the 150 s measurement window.

## 3. Not tested, and what is left

- **Real agents.** One real Vapi call (Marlo) through the queue passed. No real LiveKit-agent call yet.
- **Several worker pods.** One pod was tested. Pub/sub and the queue are built for many; a two-pod run is cheap.
- **Load-lab driver.** Driver mode still posts to `/simulations`, which is gone; capacity waves in driver mode need
  the driver to enqueue jobs instead (planned, not done). The 40-call run through the backend covers capacity at
  the load test's clean limit.
- **The stored report drops `artifact.events` and `audio`.** The backend's DTO strips fields it does not read, as
  intended for now; they reach the listen room. Keeping them needs a DTO change when they are wanted.
- **Decisions open:** delete or keep the WAV after the MP3s are written (bucket lifecycle rule); job data (with
  ciphertext and the callback token) is kept in Redis for an hour after the call so the backstop can see it
  finished.
- **Housekeeping:** the backend worktree carries the LOCAL ONLY edits uncommitted (licence, SSRF, action logs) and
  a copied `.env`; neither is committed. `combat-ai-core-queue` commit `05ce0840` registers its queue only in the
  next commit (`2addc1dd`), so build the branch as a whole. The worker repo still ignores `docs/`.
- **Still as before:** evaluations wait for the 10-minute voice fallback (no per-turn clips, finding #7 in
  GAPS.md); not in scope here.

## 4. Running it locally

```bash
scripts/backend.sh queue                                    # combat-ai-core-queue on :3002 (VOICE_SIM_RUNTIME=queue)
SINGLE_DIR=../netra-voice-agent-queue scripts/isolated.sh up single --backend
scripts/run_one.sh <label> single <dataset-id> <agent-id> "<agent name>" "<note>"
```

Backend settings: `VOICE_SIM_RUNTIME`, `VOICE_SIM_CALL_ATTEMPTS`, `VOICE_SIM_QUEUE_WAIT_MS`,
`VOICE_SIM_GLOBAL_CONCURRENCY`, `LISTEN_LIVEKIT_URL/_API_KEY/_API_SECRET`. Worker settings: `REDIS_URL` (the
backend's Redis, database 0: its BullMQ ignores `REDIS_DB`), `QUEUE_NAME`, `WORKER_CONCURRENCY`, AWS credentials
(+ `AWS_ENDPOINT_URL_S3` for MinIO).
