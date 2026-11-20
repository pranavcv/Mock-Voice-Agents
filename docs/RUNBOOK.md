# Load test runbook

Step by step, from an empty staging environment to a capacity report. The "why" is in JOURNEY.md, and what is not
covered is in GAPS.md.

## 0. Hosts

| Host | Runs | Notes |
| ---- | ---- | ----- |
| livekit VM | `livekit/livekit-server:v1.13.11` with `deploy/livekit.yaml` | Host networking; UDP 50000-60000 and TCP 7880-7881 open to the SUT and the backend. |
| SUT nodes | netra-voice-agent, netra-bridge, netra-recorder (production images) | Production-like sizes with **explicit CPU and memory limits**. Run `deploy/docker-compose.node-agents.yml` on plain VMs; on Kubernetes use the Netdata chart and kubelet cAdvisor. |
| loadlab VM | `deploy/docker-compose.mocks.yml` + `deploy/docker-compose.observability.yml`, and `loadlab drive` | Never on a SUT node. |

## 1. Corpus (once)

```bash
# DailyTalk (preferred: real dialogue). From https://github.com/keonlee9420/DailyTalk (Google Drive link there;
# the lhotse recipe fetches the same zip with `gdown --fuzzy`). Unzip so raw/dailytalk/metadata.json exists.
uv run loadlab corpus build --source dailytalk --input raw/dailytalk --out corpus-data --max-per-role 800

# Fallback: Mini LibriSpeech, a direct download (read speech, CC BY 4.0). Needs ffmpeg.
curl -LO https://www.openslr.org/resources/31/dev-clean-2.tar.gz && tar xzf dev-clean-2.tar.gz -C raw
uv run loadlab corpus build --source librispeech --input raw/LibriSpeech --out corpus-data --max-per-role 300
```

Store `corpus-data/` in a bucket and copy it to the loadlab VM. Never commit it.

## 2. Bring up the loadlab VM

```bash
LOADLAB_DOMAIN=loadlab.staging.example.com docker compose -f deploy/docker-compose.mocks.yml up -d --build --scale mock-aut=2
GRAFANA_ADMIN_PASSWORD=... docker compose -f deploy/docker-compose.observability.yml up -d
```

- Edit `deploy/prometheus/targets/*.json` for the SUT nodes, the workers' metrics ports and livekit-server, then
  `curl -X POST localhost:9090/-/reload`.
- Scale mock-aut to about one replica per 150 concurrent calls.

## 3. Point the system at it

**SUT workers (env)**
- `LIVEKIT_URL`, `LIVEKIT_API_KEY`, `LIVEKIT_API_SECRET` → the self-hosted livekit-server.
- `PROMETHEUS_PORT` (from the netra-voice-subsystems branch `feat/prometheus-port`): use a different port per service
  on a shared node (9100, 9102, 9103).
- `NUM_IDLE_PROCESSES` as in production.
- `terminationGracePeriodSeconds` above `DRAIN_TIMEOUT_SECONDS + 10`.
- For driver runs: nva's `NETRA_BACKEND_URL=http://<loadlab-vm>:8090`, the driver's report sink.

**livekit-server webhooks:** both the backend and `http://<loadlab-vm>:8090/livekit/webhook` (`deploy/livekit.yaml`).

**Backend, for runs through the product**
- Use the self-hosted LiveKit for the test window.
- Set `VOICE_SIM_TIMEOUT_GRACE_MS` to about 180000.
- Pipeline: all three stages provider `openai`, base URL `http://<loadlab-vm>:8766/v1`, any non-empty key. Models:
  real names get the default profile; `loadlab-fast`, `loadlab-slow`, `loadlab-flaky` and `loadlab-short` pick other
  profiles.
- Custom websocket agents: one per AUT profile, URL `wss://<LOADLAB_DOMAIN>/ws?profile=<name>`. Profiles are in
  `profiles/aut.yaml`: `realistic`, `minimal`, `no-transcripts`, `firehose`, `telephony`, `hd`, `talkative`, `slow`,
  `chaos`. Query overrides: `sr`, `turns`, `events`, `silence`, `tool_p`, `think_ms`, `endpoint_ms`, `frame_ms`, `seed`.

## 4. Check the mocks before any test

```bash
loadlab bench --url "ws://<loadlab-vm>:8765/ws?profile=realistic" --corpus corpus-data --connections 300 --seconds 120
```

**Pass:** the dashboard's "Mock health" row stays flat: loop lag p99 under 20 ms, no frames sent after their playout
time, and mock CPU under about 0.8 core per replica. Otherwise add replicas. Results only count while the mocks are
healthy.

## 5. Campaign

Use the same scenario for every test (fix `--max-duration` and `--max-turns`) so steps are comparable. Run each test
into its own `--out` directory, then `loadlab verify --out <dir> --aut-records out/aut-calls.jsonl --s3-bucket <bucket>`.

| # | Test | Command (driver) | Look at |
|---|---|---|---|
| 0 | Smoke | one run through the backend UI, plus `drive --steps 1 --hold 120` | The item looks like any completed test; `verify` is all green |
| 1 | Baseline | `drive --steps 1 --hold 1200` | Per-call latency and resource floor (the reference for every SLO) |
| 2 | Ramp | `drive --steps 1,5,10,20,40,60,80 --hold 600` | First step that breaks an SLO = the knee; worker load against 0.7; OOM; `not_served` |
| 3 | Soak | `drive --steps <70% of knee> --hold 7200` | RSS slope per job process (leaks), FDs, S3 multipart, recorder drift |
| 4 | Spike | `drive --spike <70% of knee> --spike-window 30 --hold 600` | Job start time p95, cold starts against `NUM_IDLE_PROCESSES`, dispatch to `bridge.connected` |
| 5 | Preload A/B | test 2 again with `LIVEKIT_AGENTS_PRELOAD_LOCAL_INFERENCE=0` on nva | Memory per nva worker; nothing else should change |
| 6 | Heavy AUT | test 2 with `?profile=firehose` and `?profile=hd` | Cost of the bridge event path and of 48 kHz resampling |
| 7 | Faults | `?profile=chaos` and model `loadlab-flaky` at 70% of knee | Failures stay per call and are reported correctly; no cascade |

**SLOs per step** (tune after test 1):
- success rate (`summary.json`) at least 99%;
- persona response p95 no more than baseline + 500 ms;
- uplink gaps over 100 ms below 0.1% of frames;
- `launch_to_first_audio_s` p95 under 10 s;
- no OOM kills, no worker deregistration, no CPU throttling.

Profile at the knee: `py-spy record -p <job pid> -d 60 -o flame.svg` on one nva, one bridge and one recorder job
process, plus `GET :8081/worker` on each worker.

## 6. Report

Per service:
- idle baseline plus marginal CPU and memory per call (slopes from the "Resources" row across steps);
- calls per pod at the knee;
- recommended requests and limits, `load_threshold` and `NUM_IDLE_PROCESSES`;
- pods per N concurrent calls;
- the bottlenecks, ranked.

Add anything new that the test could not cover to GAPS.md.

## Results template

| Step (calls) | Success | Persona p95 | Gaps | First audio p95 | nva CPU/call | nva MiB/call | bridge CPU/call | recorder CPU/call | Notes |
|---|---|---|---|---|---|---|---|---|---|
| 1 | | | | | | | | | |
