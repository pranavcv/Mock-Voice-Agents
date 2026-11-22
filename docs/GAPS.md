# What this load test does not cover (yet)

Keep this list current: every shortcut taken to make load testing affordable is here, with what closing it needs.

## Providers: only the OpenAI batch path is exercised

nva builds STT/LLM/TTS from the run's pipeline config (`netra-voice-agent/src/netra_voice_agent/pipeline/providers.py`).
Every provider parses `baseUrl`, but **only the OpenAI adapters pass it on** (`_openai()`). So the fakes are
OpenAI-compatible, and the load test measures this client path:

| Stage | Path tested | How production providers differ |
| ----- | ----------- | ------------------------------- |
| STT | OpenAI `whisper-1`: batch, one `POST /audio/transcriptions` per VAD segment (`StreamAdapter` + Silero) | Deepgram, Cartesia, ElevenLabs `scribe_v2_realtime` stream audio continuously over a websocket: more network, different CPU, interim transcripts |
| LLM | OpenAI streaming chat completions | Gemini streams over its own API; similar shape |
| TTS | OpenAI `gpt-4o-mini-tts`: one request per sentence, SSE with base64 MP3, nva decodes MP3 | Cartesia, ElevenLabs, Deepgram stream PCM over a websocket: no MP3 decode, different chunking |

To close it, Deepgram STT first (most likely in production):
1. nva: pass `base_url=s.base_url` to the `deepgram`, `cartesia` and `elevenlabs` factories in `providers.py` (one line
   each, through `_drop_none`; the plugins accept it: `deepgram/stt.py` `base_url`, `cartesia/tts.py` `base_url`, ...).
   Gemini needs `http_options=types.HttpOptions(base_url=...)`.
2. loadlab: a protocol-faithful websocket fake per provider (Deepgram `/v1/listen` `Results` messages with
   `is_final`/`speech_final`; Cartesia/ElevenLabs streaming TTS), reusing `corpus.py` and `vad.py`.

## Agent-under-test connectors: only the custom websocket

- **Vapi**: not tested. Mockable with **no code change**: the bridge reads `VAPI_BASE_URL`. A fake needs
  `POST /call` returning `{id, transport.websocketCallUrl, monitor.controlUrl}` and a websocket speaking Vapi's message
  types (`status-update`, `transcript`, `speech-update`, `user-interrupted`, ...); see
  `netra-bridge/src/bridge/connectors/vapi.py` and `events/vapi.py`. The mock AUT's turn-taking can be reused as is.
- **LiveKit AUT**: not tested. Each call then adds a second room and a second WebRTC peer inside the bridge, so SFU and
  bridge load are roughly double per call. Starting point: `netra-bridge/dev/fake_livekit_aut.py` (an echo agent).

## Environment differences from production

- **LiveKit Cloud vs self-hosted.** Tests run against a self-hosted livekit-server (no per-minute bill, no plan limits,
  observable). Production on LiveKit Cloud also makes nva upload traces and session reports for every call
  (livekit-agents `record=True` default when `LIVEKIT_URL` is `*.livekit.cloud`): that CPU and network is not measured.
- **TLS.** Measured only if the mock AUT is reached over `wss://` (Caddy in `deploy/`). A `ws://` run leaves the
  bridge's TLS cost out.
- **Real provider behaviour.** Latency spikes, rate limits and outages are approximated by the fake profiles
  (`slow`, `flaky`). nva uses `max_retries=0`, so one provider error is one lost turn; real error rates are unknown.

## What the mocks cannot judge

- Conversation quality, STT accuracy, TTS naturalness: the replies are random recorded lines.
- The AUT's own latency or behaviour: the mock is not the customer's agent.
- The fake STT returns text of the right length, not what was said (the report's transcript comes from the mock AUT's
  `transcript.final` events, except in the `no-transcripts` profile).

## Known issues found while building this (outside loadlab)

- **nva ends calls as `silence` while the agent is mid-monologue** (batch STT only). The silence watchdog's clock is
  reset when the agent *starts* speaking and when a transcript arrives (`call/session.py` `_on_user_state_changed`,
  `_on_user_input_transcribed`), and batch STT only transcribes after the agent stops. An agent utterance longer than
  `silenceTimeoutMs` (default 15 s) therefore ends the call mid-sentence. Seen in the first local run with a 20+ s
  LibriSpeech monologue. Fix idea: skip the check while the far end is in `speaking` state, as the watchdog already does
  for the persona (`runner.persona_speaking`). Streaming STT hides it (interim transcripts reset the clock).
- **Dispatches silently lost by livekit-server** (3 of 69 local calls, about 4%, on two different livekit-server
  instances; seen at 3 and at 8 concurrent calls).
  - **What happens:** `CreateRoom` and all three `CreateDispatch` calls succeed, but no worker ever logs a job request,
    nobody joins, and the room expires at `emptyTimeout`.
  - **Where it fails:** livekit-server logs `failed to send job request {"error": "no servers available (received 1
    responses)"}` for all three agent names within 10 ms, and never retries.
  - **Not the workers:** in `dev` mode they always report themselves available (`load_threshold=inf`), and dispatches
    to the same workers a second later succeeded.
  - **Timing:** both misses were launched within 100 ms of another call finishing. That could be coincidence: most
    launches in a closed loop happen right after a report.
  - **Root cause unknown.** Look in livekit-server's agent dispatch (`agent/client.go`) around worker status updates
    during job teardown.
  - **Production impact:** the backend dispatches the same way, so a test item can wait for nothing until its own
    backstop fails it. Mitigation to consider: the backend checks that the three agents joined within ~15 s and
    re-dispatches or fails fast.
  - **In loadlab:** reported as `not_served` when webhooks are configured, else as `no_report` with zero join events.
    Count these at every load step.
- **nva preloads about 400 MiB of models it does not use** (`LIVEKIT_AGENTS_PRELOAD_LOCAL_INFERENCE` is only off for the
  bridge and recorder; nva uses `livekit.plugins.silero`, not `livekit.local_inference`). Planned A/B: test 5 in
  RUNBOOK.md.
- **cAdvisor cannot see containers on Docker 29 with the containerd image store** (versions 0.49.1 to 0.53.0: "failed
  to identify the read-write layer ID"). The isolated env reads cgroup v2 itself (`loadlab resources`). The staging
  compose files still use cAdvisor (now 0.53.0): check `docker info` on those hosts (`driver-type
  io.containerd.snapshotter.v1` means it will not work) and use `loadlab resources sample` there if so.
- **The backend does not limit calls in flight** (combat-ai-core `develop`, three services). `VOICE_SIM_RUN_CONCURRENCY`
  is the concurrency of the dispatch queue (`voice-sim-dispatch.worker.ts`): a dispatch job ends once the room and the
  three agent dispatches exist, so every item of a run starts within seconds, whatever the setting. A run of 40 items
  put 40 calls on the workers at once; nva's job processes were then killed for memory (3 GiB container limit) and
  items failed as "nva was shut down before the call finished". The old single-service path also started all items at
  once, but its worker answers 503 at `MAX_CONCURRENT_SESSIONS`. To run N at a time from the UI today, use datasets of
  N items and trigger them one after another.
- **Post-call parity checked (2026-11-21): both systems end in the same state** (UI runs, Postgres and MinIO checked).
  Earlier note "single service: evaluation stays Pending" was wrong: "No turns found" is logged for every voice item
  before preprocess; evaluation waits the 10-minute voice fallback, then turns and `trace_id` are built for **both**
  systems. Shared backend issues found (same code in `develop` and `loadlab-single-service`):
  - **Turn text was empty for every Netra-built trace** (both systems): `detectVoicePlatformProvider` did not know
    `netra-voice-agent`, so `nva.*` spans were read with the LiveKit keys. **Fixed locally, uncommitted, in both
    backend checkouts**: `NVA` provider in `evaluations/constants/voice-platform-field-map.ts` (+ spec).
  - **No per-turn audio clips** (both): nva's messages carry no `endTime`/`duration`, so no clips, no turn split, no
    `voice-audio-ready`; evaluation always waits the 10-minute fallback. Per-turn audio is not needed (user decision),
    so not fixed; the delay remains.
  - **Recorder failures are not detected** (three services): backend matches identity `netra-egress`, the recorder
    joins as `netra-recorder`.
  - Real single-service differences left: max-duration clock starts at session start (three services: first agent
    audio); join timeout 90 s vs 60 s; no webhook outcome metadata (only report or timeout).
- **Single service: ~300 ms holes in the line audio** whenever the persona pauses (`QUIET_AFTER_SECONDS`), at any load.
  Kept on purpose for now; to be measured with received-audio analysis.
- **The bridge and the recorder receive and discard nva's session telemetry.** nva's `AgentSession` publishes
  `lk.agent.session` byte streams and `lk.transcription` text streams into the room; LiveKit delivers them to every
  participant, and the bridge and recorder log "ignoring ... no callback attached" for each (about 4,600 and 460 per
  20-call wave, each). CPU on the processes that fall behind first under load. Fix: nva stops publishing what nobody
  in the room reads, or the bridge and recorder do not subscribe to those topics.
- **Three services: "completed" calls can be full of dropouts.** Under CPU starvation the persona's audio to the AUT
  has holes of digital silence (up to 13 s at 20 calls on 3 cores) while every report says `completed`. Only the
  received-audio check (`loadlab audio analyze`) shows it.

## Real-agent runs, 2026-11-21 (Vapi "Marlo-vapi", LiveKit "pranav loan agent"; parity builds: single `8606b2b`, three services `6187bf7`)

- **Three services refuse dispatches in a concurrent burst.** 4 Vapi calls triggered at once on 3 cores: the three
  workers spawned job processes together (SUT at 5.2 cores for a moment), crossed livekit-agents' default
  `load_threshold` (0.7, `start` mode; the subsystems repo never sets it, so production behaves the same), and
  livekit-server logged "not dispatching agent job since no worker is available". The backend does not retry, so
  3 of 4 items failed (`peers_timeout`, "bridge never joined", room closed without a report). The single service took
  the same 4-call burst with all 4 completed. The 4 LiveKit calls a few minutes later (warm workers) all completed.
  Not yet reproduced; re-run before quoting a rate.
- **The backend's audio step queues under concurrency on the single service.** Raw legs -> MP3 -> denoise costs about
  one core for ~45-55 s per 2-minute call; 4 Vapi calls finished processing 3.5 min after they ended, 4 LiveKit calls
  6.4 min after.
- **LiveKit agents cost far more CPU than Vapi on both systems** (WebRTC to LiveKit Cloud: Opus both ways, plus both
  tracks decoded for the recording). 4 concurrent LiveKit calls: single ~2.75 of 3 cores, three services ~4.65.
- **The loan agent's own telemetry now goes to the local backend** (`voice-ai-eval/voice-agent/.env`, backup
  `.env.bak-loadlab-*`), so backend CPU in LiveKit runs includes ingesting its traces and audio: not comparable
  between runs until that is controlled.

## Mock realism (2026-11-22): why real calls cost more CPU than the mock, and the fix

- **Cause:** the `realistic` mock profile sent audio only while speaking (`silence: none`) and about 100 events per
  call; real platforms stream 20 ms frames continuously (silence included) and send many more events (Vapi: about
  770 per call, partial transcripts, `llm.output` per token, `tts.progress`).
- **Fix (no code change):** agent "Iso mock agent (continuous, firehose)", URL
  `ws://172.30.0.20:8765/ws?profile=realistic&silence=fill&events=firehose`. Used for every load test from now on.
- **Result, services only, CPU-seconds per minute of call (one call each, idle-subtracted):**

  | | Old mock | Continuous + firehose mock | Real Vapi |
  | --- | --- | --- | --- |
  | Three services (nva + bridge + recorder) | 17.7 | 22.1 (8.9 + 7.7 + 5.4) | 27.3 (10.1 + 11.0 + 6.2) |
  | Single service | 6.0 | 11.8 | 13 |

- **What is left (~10-20%)** is mostly the bridge's and the single service's Vapi connector (Vapi's own message
  mix and parsing), i.e. agent-type-specific, not a mock flaw. A fake Vapi API (`VAPI_BASE_URL` / `VAPI_API_BASE`)
  would close it; not built (cost/benefit). Read load-test capacities as for custom websocket agents, and expect
  Vapi agents to need roughly 10-20% more CPU on both systems; LiveKit agents 3-5x more (WebRTC both ways).

## Overnight campaign, 2026-11-22 (parity builds: single `8606b2b`, three services `6187bf7`; continuous+firehose mock)

Every run: `out/iso/<label>-<time>/`, summary lines in `out/iso/campaign-night.log`, ledger `out/iso/LEDGER.md`.
Scripts: `scripts/run_one.sh`, `scripts/campaign_night.sh`, `scripts/campaign_soak.sh`.

- **Three services: dispatch refusals reproduced on free mocks, so not Vapi-specific.** Bursts of 4 items through the
  backend failed 3, 2 and 1 of 4 (with the Vapi run: 9 of 16 calls), 10 items failed 1, while 5 and 20 failed none.
  Every failed item matches one livekit-server `no workers with sufficient capacity` (`agenthandler.go`) for its room,
  one for one; the failure shows as "bridge never joined" or a `peers_timeout` without a report. Cause: workers in
  `start` mode report themselves full above `load_threshold` 0.7 while job processes spawn, and neither LiveKit nor
  the backend retries. Fix options: retry the dispatch in the backend, raise `load_threshold`, or more warm processes.
  (The many `not dispatching agent job since no worker is available` lines for `JT_PUBLISHER`/`JT_PARTICIPANT` are
  LiveKit's automatic dispatch, unrelated: workers are named.)
- **"Completed" hides broken audio on the three services.** 20 at once through the backend: 20/20 completed, but 17
  calls had dropouts (71 per speech minute, longest 24.9 s) and 8 ended as `silence`.
- **The `silence` end bug hits both systems at the same rate** (~5-6% of calls in the 30-minute soaks: single 28/532,
  three services 8/135). It is the shared watchdog bug above (agent monologue vs batch STT), not load.
- **Single service: one call alone costs more per minute than calls under load** (one call ~12 CPU-s per call-minute;
  4-60 at once 5-6.6). Three services do not show this (22 alone, 24-26 under load). Per-call costs in the report use
  the loaded figures (marginal cores per call). Cause not investigated.
- **Single service: 2 of 532 soak dispatches failed with `ServerDisconnectedError`** on `POST /simulations` (likely a
  keep-alive race between the client and the worker's HTTP server). The backend's client would see the same; it
  should retry once on a connection reset.
- **Open: the single service's backend cost on real Vapi calls.** Measured 25-28 backend CPU-s per call-minute on Vapi
  (1 and 4 calls) against 9.5-12 on the mock, while the three services' backend was 8-9 on Vapi and 7.6-11.6 on the
  mock. Those Vapi runs were attended (UI in use) and their backend logs were lost (overwritten before
  `scripts/backend.sh`), so the cause is unknown. One Vapi call per system, unattended, settles it (~4 Vapi minutes).
  Until then the report shows both figures.
