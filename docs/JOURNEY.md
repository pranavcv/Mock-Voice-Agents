# How we got here: decisions and why

## The problem

We need to know how many concurrent voice-test calls nva, the bridge and the recorder carry, at what CPU and memory per
call, and where call quality breaks. Testing with real providers is not affordable: every call pays STT, LLM and TTS on
both sides (our persona and the agent under test), and Vapi or LiveKit AUT plans cap concurrency well below what we
want to test.

## The approach

Replace everything **outside** our three services with mocks that speak the real wire protocols, so the services run
unmodified and cannot tell the difference. The only switches are URLs and keys, which the backend already supports.

```
 backend or `loadlab drive` ──► livekit-server (self-hosted) ◄──► nva / bridge / recorder (unchanged)
                                                                   │           │          │
                                    fake-openai (STT/LLM/TTS) ◄────┘           │          └──► S3
                                    mock-aut (custom websocket)  ◄─────────────┘
```

## Decisions

| Decision | Why |
| -------- | --- |
| **Mock AUT = custom websocket** | The cheapest connector to fake faithfully (one socket, documented protocol in `docs/websocket-protocol.md`). Vapi and LiveKit AUT are in GAPS.md. |
| **Replies are real recorded speech** | nva's Silero VAD only fires on speech, and the mock's own VAD needs the persona's speech: tones would break turn-taking on both sides. |
| **DailyTalk as the corpus** (LibriSpeech as a fallback) | Real two-speaker dialogue, turn by turn, with transcripts, CC-BY-SA 4.0. One speaker voices the AUT and the other the persona, so recordings sound like two people. LibriSpeech (CC BY 4.0) is a direct download and was used for the first local runs. |
| **Pre-render every format** | No decoding or resampling at call time: the mocks must stay far cheaper than what they load. |
| **The mock AUT has its own energy VAD and endpointing** | Without turn-taking it deadlocks (both wait) or talks over the persona. An adaptive noise floor (a percentile of recent levels) handles nva's optional background noise. It reprompts after silence, so nva's watchdog does not end calls by accident. |
| **Audio paced in real time, with 100 ms lead** | The bridge reads the socket in one ordered loop with a 200 ms playout queue: a burst delays every later event and leaves barge-in nothing to clear. Real agents stream about as fast as audio plays. Bursting is kept as a chaos knob. |
| **The mock measures our system from outside** | It receives what a customer's agent would: uplink frame continuity, and *persona response time* (end of the agent's speech to start of the persona's reply), the user-facing latency of our whole pipeline under load. |
| **Fake LLM ends calls through nva's `end_call` tool** | Otherwise every call ends on max turns or duration, and the goal-reached path is never exercised. Stateless: the persona's turn count is read from `messages`. |
| **Fake TTS returns the clip whose transcript the fake LLM chose** | Audio length tracks text length, and the recording matches the transcript. Sentences nva splits off get a clip of about the right length. |
| **Realistic latency, not zero** | Zero-latency mocks understate how many requests, sockets and buffers each call holds at once. Every delay is a log-normal from a median and a p95. |
| **Behaviour chosen by URL query (AUT) and model name (providers)** | The backend already lets you set both. One deployment plays many agents and providers, with no redeploy. |
| **Fakes are OpenAI-compatible only, for now** | Only the OpenAI adapters forward `baseUrl` today. Recorded in GAPS.md with what closing it takes. |
| **Self-hosted livekit-server for the test** | No participant-minute bill, no plan limits before ours, and its own metrics. The LiveKit Cloud upload cost is in GAPS.md. |
| **Separate repo, bridge as a dev dependency** | Kept apart from the services. Contract tests validate every mock event against the bridge's own `STANDARD_PAYLOADS` and `WebsocketMapper`, so a contract change breaks this repo's CI and not a test run. |
| **Netdata + cAdvisor + Prometheus/Grafana** | Netdata for live per-container and per-process drill-down (each call is its own job process). cAdvisor and Prometheus for the comparisons across load steps, because their metric names are stable enough to build a dashboard on. |
| **`PROMETHEUS_PORT` in the three services** | livekit-agents already has job count, worker load (the 0.7 admission threshold) and process start time. It was not exposed. An optional env var, useful in production too (branch `feat/prometheus-port` in netra-voice-subsystems). |

## What was measured while building it (dev laptop, 12 cores)

- **Mock AUT capacity:** 150 concurrent fake bridges (`loadlab bench`) use about **0.63 of one core** in one process
  (about 0.4% of a core per call). Event-loop lag was 0.4 ms mean, no downlink frame was sent after its playout time,
  and there were no uplink gaps, with both the `realistic` and `firehose` profiles. Plan about 150 calls per replica and
  scale out (`--scale mock-aut=N`; Caddy balances).
- **Mock AUT memory:** about 480 MB with a 300-clips-per-role LibriSpeech corpus at all four rates. Mostly the
  pre-rendered PCM; fewer clips or rates lowers it.
- **Local end to end** (real nva, bridge and recorder in `dev` mode, local livekit-server, MinIO), 20 calls over three
  runs:
  - 19 reported; the one that did not is the unserved dispatch in GAPS.md;
  - persona response p50 2.6-2.7 s and p95 3.0-3.1 s, which is nva's 2 s endpointing plus STT, LLM and TTS;
  - zero uplink gaps;
  - every recording present at 99% of the expected size, with both channels audible;
  - `end_call` through the fake LLM produced `goal_reached` and `goal_not_reached`;
  - the 48 kHz `firehose` agent ran clean.
- **Bugs found and fixed in loadlab along the way:** an O(n²) buffer slice in the bench client; the VAD percentile was
  recomputed on every window (now every 100 ms); the pacer counted its deliberate lead as "late"; TTS streams that nva
  closed mid-way were counted as server errors (now `client_closed`).
