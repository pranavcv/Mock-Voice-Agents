# Voice simulation: three services vs single service (final report, 2026-11-22)

Which voice-simulation runtime to go forward with: the three services (`netra-voice-subsystems`: nva + bridge +
recorder in a LiveKit room) or the single service (`netra-voice-agent`: one process per call). Both were brought to
feature parity first, then measured on the same hardware with the same scenarios. Raw data for every run is under
`out/iso/<run>/` (git-ignored; index in `out/iso/LEDGER.md` and `out/iso/campaign-night.log`); how to reproduce is
in [CONTEXT.md](CONTEXT.md); every caveat is in [GAPS.md](GAPS.md).

## Summary

**Recommendation: go forward with the single service.** It does the same job with about a quarter of the CPU and a
third of the memory per call, carries about 4x as many calls before the audio degrades, needs LiveKit only for
calls someone listens to live (a free or $50 plan at any volume, against $125 to Enterprise for the three
services), and has none of the dispatch failures the three services show under bursts.

| On 3 CPU cores / 6 GiB, same scenarios | Three services | Single service |
| --- | --- | --- |
| Calls at once with clean audio | **10** (first dropouts at 12, broken at 14) | **40** (first small dropouts at 50, degrades gradually to 80) |
| CPU per extra call in flight | 0.38-0.47 cores | 0.08-0.11 cores |
| Memory per extra call / at idle | ~180 MiB / 1.4 GiB | ~64 MiB / 0.3 GiB |
| Time to first persona audio, p95, at the clean limit | 3.7 s | 0.7 s |
| CPU-s per call-minute: service(s) / backend / LiveKit (mock, through the product) | ~25 / 8-12 / 1.5 → **~36** | ~5.5 / 9.5-12 / - → **~16** |
| 4 calls triggered at once (product path) | **9 of 16 calls failed** (LiveKit refused dispatch) | 0 failures (in every burst, 4 to 20) |
| 30-minute soak at ~70% of the clean limit | 7 at once, 135 calls, stable, no leak | 28 at once, 532 calls, stable, no leak |
| LiveKit for custom websocket / Vapi agents | Every call (3 connections per call); plan grows with volume | Only calls someone listens to live; Build/Ship plan at any volume |

What favours the three services: the current backend (`develop`) dispatches them today; crash isolation per service;
a LiveKit-native media path. None of this outweighs the measured cost and reliability gap; the backend dispatch path
for the single service is a small, known change (it existed before).

Caveats on every number: one laptop (6 cores / 12 threads, SUT pinned to 3 cores), mocked providers and agent
(made realistic: continuous audio and a dense event stream, within 10-20% of a real Vapi call's CPU), 1-2 minute
calls. Ratios are solid; absolute capacities are for this machine.

---

## 1. The systems (as tested)

| | Three services | Single service |
| --- | --- | --- |
| Repo / branch / commit | `netra-voice-subsystems` `loadlab` `6187bf7` | `netra-voice-agent` `loadlab` `8606b2b` |
| Per call | A LiveKit room with 3 agent workers (3 job processes): nva (persona: STT, LLM, TTS, VAD), bridge (connects the agent under test), recorder (stereo MP3 to S3) | One OS process forked from a preloaded fork server; the agent's connection terminates in that process |
| Media path | Agent → bridge → LiveKit (Opus) → nva, and back; recorder subscribes to both | Agent ↔ the call's process |
| Recording | Recorder service: MP3 to S3 during the call | Raw 16 kHz legs posted to the backend, which assembles and denoises the MP3 |
| Dispatch | Backend `develop`: LiveKit agent dispatch | Old backend `loadlab-single-service`: `POST /simulations` (503 + Retry-After at capacity) |
| Needs | LiveKit server (or Cloud), Redis, S3 | Nothing beyond the backend (LiveKit only when the agent under test is a LiveKit agent, in the customer's project) |
| SDK | livekit-agents 1.8.11, Python 3.13 | Same |

**Parity work done before measuring** (both sides; details in CONTEXT.md and the commits):
- Same standard event vocabulary for custom websocket agents; Vapi events ported from the bridge (tool calls,
  conversation updates, end reasons, client messages, no-denoising when background noise is set); LiveKit agents:
  join before dispatch, agent transcript and tools in the report.
- Same end-of-call report (nva format: transcript, timed messages, tool calls), same end reasons, dial timeouts,
  error paths, endpointing defaults, recordings for every agent type.
- Backend: both branches build the same turns, traces and evaluations (turn-text fix for nva-built traces committed
  on both); post-call state checked equal in the UI, Postgres and MinIO.
- Remaining small differences: listed in GAPS.md (timers, join timeout, token TTL).

## 2. How it was tested

- **Isolated environment**: the system under test pinned to cores 0-2 (6 threads) with 6 GiB (three services split
  3 / 1.5 / 1.5 GiB); LiveKit, Redis, MinIO, mocks, monitoring and the driver on the other cores. Same warm processes
  (2), same images per commit, same log level.
- **Mocks** (free, repeatable): an agent under test speaking the custom websocket protocol (recorded speech, its own
  turn-taking, tool calls, hang-ups) and OpenAI-compatible STT/LLM/TTS fakes with realistic latency.
- **Mock realism check against real agents.** Real platforms stream audio continuously and send many events (Vapi:
  ~770 per call). The mock now does the same (`silence=fill&events=firehose`). CPU per call-minute, one call each:

  | | Old mock | Realistic mock | Real Vapi |
  | --- | --- | --- | --- |
  | Three services | 17.7 | 22.1 | 27.3 |
  | Single service | 6.0 | 11.8 | 13.0 |

  The rest (10-20%) is Vapi-specific message handling. Real LiveKit agents cost 3-5x more on both systems (WebRTC
  to the customer's LiveKit both ways).
- **Two ways of driving load**:
  - *Product path* (backend mode): the local backend dispatches a dataset of N items; all N start at once. Measures
    the backend's post-call work too, and the dispatch path.
  - *Driver* (driver mode): the load driver plays the backend; waves of N calls at once, and closed-loop soaks.
- **Audio check**: the mock agent saves the persona audio it receives; `loadlab audio analyze` rebuilds what a
  listener with a 60 ms buffer hears and counts dropouts inside speech (late audio and digital silence). Validated by
  listening. This is the "does it still sound right" criterion: a call can report `completed` and be full of holes.

## 3. Results

### 3.1 Capacity: one wave of N calls at once (driver, realistic mock, 2-minute cap)

| N | System | Healthy | Calls with dropouts | Dropouts per speech minute | Longest | First audio p95 | CPU pressure |
| --- | --- | --- | --- | --- | --- | --- | --- |
| 4 | Three services | 4/4 | 0 | 0 | - | 1.1 s | 0.02 |
| 6 | Three services | 5/6 | 0 | 0 | - | 1.7 s | 0.06 |
| 8 | Three services | 8/8 | 0 | 0 | - | 2.4 s | 0.11 |
| 10 | Three services | 9/10 | 0 | 0 | - | 3.7 s | 0.28 |
| 12 | Three services | 12/12 | 3 | 1.7 | 0.2 s | 3.8 s | 0.63 |
| 14 | Three services | 14/14 | **12** | **38** | **5.7 s** | 6.6 s | 0.92 |
| 16 | Three services | 16/16 | 14 | 12.6 | 1.2 s | 9.0 s | 0.91 |
| 10 | Single | 10/10 | 0 | 0 | - | 0.02 s | 0.00 |
| 20 | Single | 18/20 | 0 | 0 | - | 0.08 s | 0.02 |
| 30 | Single | 29/30 | 0 | 0 | - | 0.3 s | 0.10 |
| 40 | Single | 37/40 | 0 (max 15 ms) | 0.3 | 15 ms | 0.7 s | 0.29 |
| 50 | Single | 46/50 | 13 | 1.0 | 74 ms | 1.9 s | 0.81 |
| 60 | Single | 58/60 | 16 | 1.2 | 1.2 s | 3.2 s | 1.00 |
| 80 | Single | 78/80 | 34 | 2.5 | 3.5 s | 5.2 s | - |

- **Clean limit on 3 cores: three services 10, single service 40.** Both reach it at about 4.1-4.4 of 6 threads busy;
  past CPU pressure ~0.6 the audio starts to break.
- **They break differently.** The three services fall off a cliff (12 → 14: from 1.7 to 38 dropouts per minute, holes
  of seconds). Each call is three Python processes that must each move a frame every 20 ms plus a relay hop through
  LiveKit; a starved producer means frames never made, which arrive as digital silence. The single service degrades
  slowly (one process per call, no relay hop).
- Unhealthy calls up to the limit are the shared `silence` end bug (both systems, ~5%; GAPS.md), not load.
- Status hides it: at 14 and 16 calls every three-service call reported healthy while 12-14 of them had holes.

### 3.2 Through the product: N items triggered at once from the backend

| N | Three services | Single service |
| --- | --- | --- |
| 4 | 1/4, 2/4, 3/4 completed (three runs) + Vapi 1/4 | 4/4 (+ Vapi 4/4, LiveKit agent 4/4) |
| 5 | 5/5 | 5/5 |
| 10 | 9/10 | 10/10 |
| 20 | 20/20, but **17 with dropouts** (71/min, up to 24.9 s) and 8 ended as `silence` | 20/20, no dropouts |

**Every three-service failure was a LiveKit dispatch refusal** ("no workers with sufficient capacity", one per failed
room): while job processes spawn, the workers report themselves over livekit-agents' `load_threshold` (0.7, the
default, also in production), LiveKit drops the job, and nothing retries. The item fails a minute later as "bridge
never joined". Whether a burst hits it is timing luck (4 failed more than 20). Fixable (retry in the backend, higher
threshold, more warm processes), but it is how production behaves today.

### 3.3 Cost per call-minute (CPU-seconds per minute of call, above idle)

| Load | System | Service(s) | Backend | LiveKit | Total |
| --- | --- | --- | --- | --- | --- |
| Mock, 5-20 at once (product path) | Three services | 24-26 | 7.6-11.6 | 1.4-1.6 | **~36** |
| Mock, 4-20 at once (product path) | Single | 4.9-5.8 | 9.5-12 | - | **~16** |
| Driver waves (marginal cores per call × 60) | Three services | 23-28 | - | ~2 | |
| Driver waves (marginal cores per call × 60) | Single | 4.8-6.7 | - | - | |
| Real Vapi, 1 call | Three services | 27.2 | 7.6 | 2.4 | 37 |
| Real Vapi, 1 call / 4 at once | Single | 13.0 / 13.6 | 25.6 / 28.4 (open, see below) | - | 39 / 42 |
| Real LiveKit agent, 4 at once | Three services | 74.7 | (polluted) | 3.9 | |
| Real LiveKit agent, 4 at once | Single | 38.9 | (polluted) | - | |

- **The service CPU gap is ~4.4x** under load (0.41-0.43 vs 0.093-0.098 cores per call in the soaks), about 2x
  for real LiveKit agents (both pay for WebRTC to the customer's agent).
- **The backend's share is about the same** for both on the mock: the single service's backend assembles and
  denoises the MP3 from raw legs; the three services' backend decodes, denoises and splits the recorder's MP3.
- **Open:** on the real Vapi runs the single service's backend cost 25-28 CPU-s per call-minute (2.5x its mock
  figure); the three services' backend did not change. Those runs were attended and their backend logs were lost, so
  this is unexplained; one unattended Vapi call per system settles it (~4 Vapi minutes). If it holds for Vapi,
  total per-call CPU on Vapi is about even, and the single service's advantage on Vapi is capacity, reliability and
  no LiveKit, not CPU. The services-only gap is unaffected.
- Single service: one call alone costs ~12 CPU-s per minute; under load 5-6.6 (the three services do not show this).
  Capacity planning uses the loaded figures.
- The single service's backend processing queues after bursts (3.5-6.4 min after 4 real calls; ~10 min after 40
  mock calls) since it runs after the call; the three services' recorder encodes during the call.

### 3.4 Soak: 30 minutes at ~70% of the clean limit (driver, closed loop)

| | Three services, 7 in flight | Single, 28 in flight |
| --- | --- | --- |
| Calls | 135 (127 healthy, 94%) | 532 (502 healthy, 94%) |
| Unhealthy | 8 `silence` (shared bug) | 28 `silence` (shared bug), 2 dispatch errors (`ServerDisconnectedError`) |
| Dropouts | 11 calls, 0.25 per speech minute, longest 42 ms | 24 calls, 0.16 per speech minute, longest 28 ms |
| First audio p95 | 0.66 s | 0.01 s |
| CPU | ~2.9 cores (nva 1.1-1.4, bridge 0.9-1.0, recorder 0.5-0.8) + LiveKit 0.16 | ~2.6 cores |
| Memory | flat: nva 1.46 GiB, bridge 575 MiB, recorder 670 MiB | flat ~2.1 GiB; idle after: 447 MiB (312 before) |

Both are stable at sustained load: no memory growth, no degradation over time.

## 4. Cost model

### 4.1 Compute (system under test only, provisioned for peak concurrency)

Capacity per 6 vCPU (this test's 3 cores / 6 threads): three services 10 calls, single 40. At an illustrative
$0.0425 per vCPU-hour (AWS c6i on-demand; use your own rate), running 24/7:

| Peak concurrent calls | Three services | Single service |
| --- | --- | --- |
| 20 | 12 vCPU, ~$370/month | 6 vCPU, ~$190/month |
| 100 | 60 vCPU, ~$1,860/month | 18 vCPU, ~$560/month |
| 500 | 300 vCPU, ~$9,300/month | 78 vCPU, ~$2,400/month |

Memory follows the same direction (180 vs 64 MiB per call, plus 1.4 vs 0.3 GiB idle per node). Autoscaling lowers
both bills but not the ratio. The backend's audio work is about the same for both (section 3.3).

### 4.2 LiveKit Cloud (every call for the three services; live listening only for the single service)

From livekit.com/pricing (read 2026-11-22; sources and quotes in [COST-SOURCES.md](COST-SOURCES.md)):

| | Ship | Scale | Enterprise |
| --- | --- | --- | --- |
| Base | from $50/month | from $500/month | custom |
| WebRTC minutes included, then | 150,000, then $0.0005/min | 1.5M, then $0.0004/min | custom |
| Concurrent connections | 1,000 → **~333 calls** | 5,000 → **~1,666 calls** | custom |
| Data transfer included, then | 250 GB, then $0.12/GB | 3 TB, then $0.10/GB | custom |

- Our workers are self-hosted, so the "agent session minute" meter ($0.01/min per agent, 20 concurrent sessions on
  Ship) does not apply; each of nva, bridge and recorder is a WebRTC connection: **3 connection-minutes per
  call-minute**, ~$1.2-1.5 per 1,000 call-minutes past the allowance, plus ~1 MB of transfer per call-minute.
  Confirm with LiveKit sales that self-hosted agents bill as connection minutes.
- Example: 100,000 call-minutes a month = 300,000 connection minutes: Ship $50 + $75 overage; Scale $500 flat.
  **The concurrency cap matters more than the minutes**: Ship stops at ~333 concurrent calls, Scale at ~1,666;
  beyond that, Enterprise or self-hosting.
- Self-hosting LiveKit instead: no per-minute bill, but an SFU to run, scale and secure (and its CPU: ~0.2 cores
  per 10 calls here).
- If the agent under test is a LiveKit agent, both systems join the customer's LiveKit project: that bill is not ours
  in either design.
- Single service: LiveKit only for live listening. A call joins the platform's LiveKit room only when someone opens
  it live (`POST /simulations/{id}/listen`); every other call never touches LiveKit. Each listened call is 2
  connections (the call + the listener), so the plan follows the number of people listening, not call volume: Build
  (free, 5,000 minutes = ~40 listening hours a month, 100 connections) or Ship ($50). It sends both raw 16 kHz legs to
  the backend (~64 KB/s per call, ~50 Mbit/s at 100 calls) for the recording.

Monthly LiveKit Cloud bill (custom websocket / Vapi agents; ~1 MB transfer per call-minute stays within allowances):

| Load | Three services | Single |
| --- | --- | --- |
| Peak 20 calls, 100k call-minutes | Ship: $50 + $75 = **$125** | Build $0 or Ship $50 |
| Peak 100, 500k call-minutes | Scale: **$500** (1.5M minutes included) | Build $0 or Ship $50 |
| Peak 500, 2M call-minutes | Scale: $500 + 4.5M x $0.0004 = **$2,300** | Build $0 or Ship $50 |
| Peak 2,000 calls | **Enterprise** (6,000 connections > Scale's 5,000) | Build $0 or Ship $50 |

### 4.3 In proportion

Provider costs (STT, LLM, TTS) are typically $0.03-0.07 per call-minute, i.e. $30-70 per 1,000 call-minutes: far
above either system's compute or LiveKit cost. The runtime choice is mostly about **capacity, reliability and
operations**, where the gap is large; in money it is roughly a 3-4x smaller compute bill and no LiveKit bill.

## 5. Fairness

- Same hardware, cores, memory, warm processes, scenarios, mocks and SDK version for both; the system under test
  never shared cores with the infrastructure. Three services got their memory split by need (nva 3 GiB).
- Both systems got the same parity fixes before measuring; neither got performance tuning.
- Known cheap wins left on the table for the three services (not applied, to test them as they ship): nva publishes
  session telemetry streams that the bridge and recorder receive and discard (thousands per wave); nva preloads
  ~400 MiB of unused models; `load_threshold` and dispatch retry. They would help the dispatch failures and some CPU,
  not a 4x gap: the per-call cost is three processes and a WebRTC relay.
- Left on the table for the single service: ~300 ms holes in the line audio between persona utterances (by design,
  not inside speech; not audible in the checks), the one-call overhead, the open Vapi backend figure.
- LiveKit was self-hosted in the tests; LiveKit Cloud moves the SFU's CPU off our bill and adds network latency,
  neither of which changes the comparison of our side.
- Only the OpenAI batch provider path was load-tested (GAPS.md): streaming providers change nva's work in the same way
  for both, since both run the same nva pipeline code.

## 6. Findings to fix, whichever system is chosen

1. **Three services: dispatch refusals in bursts** (section 3.2): add a backend retry / join check; raise
   `load_threshold`.
2. **Three services: "completed" calls with broken audio** under CPU starvation: status alone cannot be trusted;
   size for the clean limit, or alert on the workers' loop lag.
3. **Both: `silence` endings while the agent is mid-monologue** (~5% of calls; batch STT; GAPS.md).
4. **Backend: no limit on calls in flight** (`develop` starts every item of a run at once; 40 items killed nva for
   memory earlier). The single service answers 503 at capacity with Retry-After; the backend should honour it.
5. **Backend: recorder failures not detected** (identity `netra-egress` vs `netra-recorder`).
6. **Backend: evaluation always waits the 10-minute voice fallback** (no per-turn clips; both systems).
7. **Single service: retry `POST /simulations` once on a connection reset** (2 of 532 in the soak).
8. **livekit-server silently loses ~4% of dispatches** in earlier runs (root cause unknown; GAPS.md).
9. **nva's telemetry streams reach every participant**; nva preloads unused models.

## 7. If the single service is chosen

1. Backend `develop`: restore the single-service dispatch path (it exists on `loadlab-single-service`), honour 503 +
   Retry-After, retry on connection reset.
2. Settle the Vapi backend figure (one unattended Vapi call per system).
3. Production sizing: start from 40 calls per 6 vCPU per node minus headroom (e.g. 28, the soak level), `MAX_CONCURRENT_
   SESSIONS` set to that, scale on the worker's in-flight metric.
4. Drop the `chore(local): LOCAL ONLY` commits from both backend branches before merging anything.
