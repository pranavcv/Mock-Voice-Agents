# Voice simulation: three services vs single service (interim report, 2026-11-21)

Interim, not the final recommendation: what each system is, what it can do, how they were tested, every result so
far, and what is still open. Raw data for every run is under `out/iso/<run>/` (git-ignored); how to reproduce is in
[CONTEXT.md](CONTEXT.md).

## Summary

- **Capacity.** On the same 3 CPU cores and 6 GiB, the three services fail most calls at 20 to 40 calls at once
  (19 of 40 completed, about 10 healthy), and are already saturated at about 4-6 calls. The single service completed
  40 of 40 at 40 at once, with persona response p95 4.0 s.
- **Cost.** Per minute of call, the single service uses about **5x less CPU** than the three services (7.2 against
  36.7 CPU-seconds), and about **3x less** counting the backend and LiveKit (18 against 52). Memory per extra call is
  about 64 MiB against about 235 MiB; at idle, 0.32 GiB against 1.36 GiB.
- **Audio.** Under overload the three services leave holes of 1.5-12 s in the audio the agent hears. The single
  service leaves holes of up to about 0.3 s whenever the persona pauses (it sends silence only after 300 ms of
  quiet), at any load; at 40 calls the largest was 0.57 s. Whether these short holes are audible is not yet measured.
- **Recording cost is not shifted to the backend.** The backend spends about the same per call for both systems
  (10.6 against 12.7 CPU-seconds per call-minute).
- **Functionally**, the single service now matches the three services on the custom websocket path (event
  vocabulary, nva's end-of-call report with transcript and tool calls, metrics, same SDK). The main gaps left are
  backend-side (section 5).

Caveats on every number: one laptop (6 cores / 12 threads), mocks for providers and the agent, a short call
(about 96 s), and small samples. Treat ratios as indicative, not as sizing.

---

## 1. The systems

### Three services (netra-voice-subsystems, branch `loadlab`, `0fdc288`)

One LiveKit room per call, with three LiveKit agent workers in it:

| Service | Role |
| --- | --- |
| `netra-voice-agent` (nva) | The simulated caller: STT, LLM, TTS, VAD; ends the call; sends the end-of-call report |
| `netra-bridge` | Connects the agent under test (custom websocket, Vapi or LiveKit agent) to the room; maps its events to the standard vocabulary |
| `netra-recorder` | Mixes both sides into stereo, encodes MP3, uploads to S3 during the call |

- Needs a LiveKit server, Redis (per-run config) and S3.
- Dispatched by the current backend (`combat-ai-core` `develop`) through LiveKit agent dispatch.
- 3 OS processes per call (one job process per service), plus warm idle processes in each worker.
- Branch contents: `develop` `7faf2ac` + standard AUT event vocabulary (`68ecbbe`) + optional `PROMETHEUS_PORT`
  (`0fdc288`). livekit-agents 1.8.11, Python 3.13.

### Single service (netra-voice-agent, branch `loadlab`, `e404e3b`)

One HTTP worker (`POST /simulations`) that runs the whole call in one OS process per call, forked from a preloaded
fork server (`feat/livecall`). The agent's websocket connects straight to that process: no LiveKit room, no Opus.

- Branch contents: `feat/livecall` `609be1f` +
  - `27bf05c` standard websocket event vocabulary (same as the bridge);
  - `cd43d4c` livekit-agents pinned to 1.8.11 on Python 3.13 (same as the three services); preload list re-recorded;
    onnxruntime telemetry thread disabled (it broke the one-thread fork server);
  - `dcc54a9` optional `PROMETHEUS_PORT` (`nva_single_*` metrics);
  - `6d285bf` end-of-call report in nva's exact format (transcript, timed messages, tool calls, `integrationType`);
  - `e404e3b` call audio filed under the run item id (how the backend links it to the item).
- Dispatched only by the old backend (`combat-ai-core` `loadlab-single-service`, `6622ffc2` + `5da92454`); `develop`
  removed that path.

### Capabilities side by side

| Capability | Three services | Single service |
| --- | --- | --- |
| Agent types | Custom websocket, Vapi, LiveKit agent (standard events for all) | Custom websocket (standard events); Vapi and LiveKit with older event handling |
| Media path | Agent → bridge → LiveKit (Opus) → nva, and back | Agent → the call's process |
| Line audio | Continuous 20 ms frames | Silence only after 300 ms of quiet (gaps up to ~300 ms) |
| Recording | Recorder service: stereo MP3 to S3 during the call | Raw 16 kHz legs to the backend, which assembles the MP3 |
| End-of-call report | nva format (transcript, messages, tool calls) | Same format since `6d285bf` |
| Conversation trace in the UI | Yes | Yes with the updated old backend (`5da92454`); evaluation step still pending (section 5) |
| Back-pressure | None: the backend starts every call of a run at once | 503 at `MAX_CONCURRENT_SESSIONS`, with Retry-After |
| Crash isolation | Per process, per service | Per call process |
| Duplicate dispatch protection | No | Yes |
| Live listen | No | Yes (`/simulations/{id}/listen`) |
| Metrics | `PROMETHEUS_PORT` (livekit-agents worker metrics) | `PROMETHEUS_PORT` (calls in flight, capacity, dispatch outcomes, spawn time, durations, end reasons, loop stalls) |
| Extra infrastructure | LiveKit server, Redis, S3 | None beyond the backend |
| Supported by current backend (`develop`) | Yes | No |

---

## 2. How it was tested (netra-voice-loadlab)

Everything outside the systems under test is mocked, so runs cost nothing and are repeatable:

- **Mock agent under test** (`loadlab aut`): speaks the custom websocket protocol, answers with recorded speech
  (LibriSpeech corpus), takes turns with its own VAD, calls tools, hangs up. It also measures from outside: persona
  response time and gaps in the audio it receives.
- **Fake OpenAI providers** (`loadlab providers`): STT, streaming LLM (ends calls through nva's `end_call` tool) and
  TTS (returns corpus clips), with realistic latency.
- **Load driver** (`loadlab drive`): plays the backend for either system (`--system multi|single`), closed-loop
  concurrency, `--max-calls`, scenario lists (`profiles/compare-20.json`).
- **Resource sampler** (`loadlab resources`): per-container CPU, memory, CPU pressure from cgroup v2, plus a host
  process group (the backend and its ffmpeg runs). Reports cost per calls in flight and CPU-seconds per call,
  including work after the call ends. (cAdvisor cannot read Docker 29's containerd image store.)
- **Isolated environment** (`scripts/isolated.sh`): the system under test on CPU cores 0-2 with 6 GiB (single: all
  of it; three services: 3 / 1.5 / 1.5 GiB); LiveKit, Redis, MinIO, mocks, monitoring and the driver on cores 3-5.
  Images tagged by commit; every run writes a manifest. Two modes: **driver** (the driver plays the backend) and
  **backend** (a local combat-ai-core dispatches, so runs appear in the UI).
- **UI datasets** (local backend): "loadlab compare 20 (mock)" (40 scenarios: 20 distinct, each twice, 6 with
  background noise, 2-minute cap) and "loadlab cost 4 (mock)" (4 scenarios), agent "Iso mock agent"
  (`ws://172.30.0.20:8765/ws?profile=realistic`), provider "mock-models" (`http://172.30.0.21:8766/v1`).

---

## 3. Results

All in the isolated environment unless noted. "Gaps" are holes in the persona audio the agent receives.

### 3.1 Light load (driver, 1 then 2 calls at once, 60 s calls, 5 calls each)

| | Three services | Single service (`27bf05c`, SDK 1.8.13 / py3.12) |
| --- | --- | --- |
| Healthy | 5/5 | 5/5 |
| Idle CPU / memory | 0.17 cores / 1.31 GiB | 0.02 cores / 0.32 GiB |
| Cost per extra call | 0.58 cores, 181 MiB | 0.13 cores, 63 MiB |
| Persona response p50 / p95 | 2.78 / 3.09 s | 2.53 / 2.94 s |
| Gaps over 100 ms | 0 | 365 (about 300 ms each, every call) |

### 3.2 Full load from the UI (40 calls at once, same dataset, same agent)

The backend starts every call of a run at once (section 4, finding 1), so both runs had 40 at once.

| | Three services | Single service (`27bf05c`) |
| --- | --- | --- |
| Completed | 19 / 40 | **40 / 40** |
| How calls ended | 21 failed (agents never joined, bridge peer timeouts), 9 of the completed ended as "silence" | Agent hung up 20, 2-minute cap 13, persona ended (goal) 7 |
| Persona response p50 / p95 | 4.7 / 14.3 s | 2.5 / 4.0 s |
| Largest gap per call | 1.5-12 s | 0.15-0.57 s (median 0.3 s) |
| CPU (of 6 threads) | 5.9, saturated throughout; pressure 0.93-0.97 | 4.8 average at 35-40 calls; pressure 0.58 |
| Memory peak | 4.8 GiB (bridge within 200 MiB of its limit) | 3.0 GiB |
| Recording | MP3 for about 17 calls; recorder dropped audio ~3,900 times ("fell behind") | Raw audio for all 40, assembled by the backend |

The same 40 calls through the driver at 20 at once: single service 40/40 healthy, p95 3.5 s, 3.55 cores average.

### 3.3 Cost per minute of call, including the backend

CPU-seconds per call-minute; total CPU over the run including work after the calls ended, minus idle. Three
services measured at 4 at once (20 calls, 19 completed), single at 40 at once (40 calls); calls averaged 96-98 s.

| | Three services | Single service (`27bf05c`) |
| --- | --- | --- |
| The system | nva 15.7 + bridge 12.2 + recorder 8.8 = **36.7** | **7.2** |
| LiveKit | 2.5 | - |
| Backend (Node + ffmpeg) | 12.7 | 10.6 |
| **Total** | **≈ 52** | **≈ 18** |

The backend's audio pipeline code is identical in both backend branches. For the single service it assembles raw
chunks and encodes the MP3; for the three services it ingests nva's trace and decodes, denoises and splits the
recorder's MP3. Similar work, different steps. The single service's audio processing queued for about 10 minutes
after 40 calls; the three services' finished about 2 minutes after the last of 20.

### 3.4 Functional check of the parity work (single service `e404e3b`, old backend `5da92454`, 4 calls from the UI)

- 4/4 completed; reports accepted in nva format (`traceSource: nva`), turns and cost shown in the UI.
- Conversation traces in ClickHouse: one per call, 39-67 spans (user and agent turns, LLM, TTS, tool calls).
- Audio stored under the item id and assembled into the session MP3.
- **Open:** the evaluation step stays "Pending" and the item gets no `trace_id`: the backend finds "no turns" for
  the item (section 5).

### 3.5 Stutter: dropouts in the audio the agent hears (driver, one wave of N calls, no background noise)

The mock saves the persona audio it receives; `loadlab audio analyze` rebuilds what a listener with a 60 ms buffer
hears and counts dropouts **inside speech** (speech on both sides): late audio (the buffer ran dry) and digital
silence inside speech (audio the sender lost). Pauses between sentences and turns are not counted. Single service
`e404e3b`, three services `0fdc288`; 90 s calls.

| Calls at once | System | Healthy | Calls with dropouts | Dropouts per minute of speech | Longest |
| --- | --- | --- | --- | --- | --- |
| 4 | Three services | 4/4 | 0/4 | 0 | - |
| 10 | Three services | 10/10 | 0/10 | 0 | - |
| 20 | Three services | 20/20 | **18/18 with audio** | **64** (233: 221 silent, 12 late) | **13.2 s** |
| 4 | Single | 3/4 | 0/4 | 0 | - |
| 20 | Single | 18/20 | 0/20 | 0 | - |
| 40 | Single | 40/40 | 2/40 | 0.18 | 3.8 ms |

- **The three services stutter badly at 20 calls on 3 cores**, while every call still reports `completed`: the
  persona's speech has holes of 20 ms to 13 s (most 50-300 ms) of digital silence, i.e. audio lost while nva or the
  bridge was starved. Status alone does not show it. Clean at 4 and 10.
- **The single service's ~300 ms gaps all fall between utterances**, not inside speech (about 40 underruns per call,
  none flanked by speech): it stops sending only when the persona is quiet. No audible stutter up to 40 calls.
- Unhealthy single-service calls (1 at 4, 2 at 20) ended as `silence` (the shared silence-during-monologue bug), not
  from audio problems.

**Why the three services stutter (20-call wave, from their logs and cgroup data):** CPU starvation of real-time
loops. They needed 5.9 of 6 threads and waited for a CPU 60-94% of the time (at 10 calls: 3.7 threads, 11-17%).
Each call is three Python processes (nva, bridge, recorder) that must each move a frame every 20 ms; starved, their
event loops stalled: nva 416 times (max 3.8 s), bridge 151 (max 13.6 s), recorder 135 (max 23.9 s). A stalled
producer means frames that never get made, and the LiveKit audio path fills them with silence, so most dropouts are
digital silence inside speech; the longest hole (13.2 s) matches the bridge's longest stall (13.6 s). The recorder
logged about 5,100 "mixer dropped audio" in the same wave, so recordings have holes too. Every call still reported
`completed`. The single service has one process per call and no relay hop, so a stall delays audio slightly
instead of cutting a hole into a sentence.

**Wasted work found here:** in the same wave the bridge and the recorder each received and discarded about 4,600
`lk.agent.session` data streams (and about 460 `lk.transcription` streams) that nva publishes into the room. CPU
spent on the processes that then fall behind; fixable (nva stops publishing, or the two stop subscribing).

---

## 4. Findings

1. **The backend does not limit calls in flight** (`develop`). `VOICE_SIM_RUN_CONCURRENCY` limits the dispatch
   queue, and a dispatch job ends once the room exists, so every call of a run starts within seconds. At 40 calls,
   nva's processes were killed for memory (3 GiB limit) and 28 calls failed ("nva was shut down"). To run N at a
   time today, use datasets of N items, triggered one after another.
2. **Three services under overload fail at process start**: job processes time out initializing ("error
   initializing process"), the bridge gives up waiting for nva and the recorder (`peers_timeout`), rooms close
   empty. The recorder also drops audio when starved.
3. **Single service: ~300 ms holes in the line audio** whenever the persona pauses (`QUIET_AFTER_SECONDS`), at any
   load. Decision: not fixed for now; to be measured (section 6).
4. **Single service: event-loop stalls of 250 ms-2.2 s (median ~300 ms)** while 40 call processes start at once; none
   during calls, and no crashes from the known loop-monitor segfault.
5. **livekit-server silently loses about 4% of dispatches** (3 of 69 locally; 1 of 20 again at 4 at once: "bridge
   never joined"). Root cause unknown.
6. **nva ends calls as "silence" while the agent is mid-monologue** (batch STT). Present in both systems.
7. **The backend's webhook handler still uses the old recorder identity `netra-egress`**: a recording failure no
   longer fails the item.
8. **nva preloads about 400 MiB of models it never uses** (`LIVEKIT_AGENTS_PRELOAD_LOCAL_INFERENCE`).
9. **onnxruntime 1.30+ starts a telemetry thread on import**, which breaks a one-thread fork server; disabled in the
   single service with `ORT_DISABLE_TELEMETRY=1`.
10. **cAdvisor (0.49-0.53) sees no containers on Docker 29 with the containerd image store**; replaced by
    `loadlab resources`.
11. **Three services stutter under CPU starvation while reporting success**: at 20 calls on 3 cores, 18 of 18 calls
    had dropouts inside speech (up to 13 s); none at 10. Cause above (section 3.5).
12. **nva's session telemetry streams reach every participant**: the bridge and recorder each discard thousands per
    wave (`lk.agent.session`, `lk.transcription`).

Details and fixes for 5-8 and 10: [GAPS.md](GAPS.md).

---

## 5. Open items

- **Single service in the UI: evaluation stays "Pending"** on the old backend. The report, trace and audio arrive,
  but the backend's per-turn records are not built ("No turns found"), so voice pre-processing never runs and
  `trace_id` is not set. In `develop` this comes from nva's trace; that part (and develop's recording job and
  agent-trace deadline) was not ported to `loadlab-single-service`.
- **The current backend cannot dispatch the single service.** If it is chosen, `develop` needs a dispatch path for
  it again (or the single service accepts LiveKit dispatch like nva). The report side already matches nva.
- **Single service, other agent types**: Vapi and LiveKit agents use older event handling than the bridge; a
  LiveKit agent's own transcript and Vapi tool calls are not read.
- **Single-service timers** still differ (max duration from session start, fixed 90 s "agent never spoke").
- **The cost and load numbers for the single service predate the parity work** (they used `27bf05c`: SDK 1.8.13,
  Python 3.12, no transcript report). Re-run with `e404e3b` before the final report.

## 6. Next steps

1. Re-run the 40-call UI comparison and the cost run with the current single service (`e404e3b`).
2. Step tests to find each system's limit on 3 cores: three services 1 → 2 → 3 → 4 → 6; single 20 → 30 → 40 → 60.
3. Stutter analysis without listening: save the audio the mock agent receives, detect dropouts inside speech, align
   against the known corpus clips, and score with PESQ.
4. Finish the old backend's evaluation step for single-service items (or decide the backend direction first).
5. Soak (about 1 h at 70% of the limit), spike and fault runs from the test plan.
