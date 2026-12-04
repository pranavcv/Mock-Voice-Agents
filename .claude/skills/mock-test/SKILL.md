---
name: mock-test
description: Run Netra voice simulations against the loadlab mock stack (mock STT/LLM/TTS vendors, mock custom websocket agent, mock LiveKit agent) instead of paid providers and real agents, locally or against a cloud environment (dev). Use when asked to do a mock test, a mock run, a load test or a profiling run of nva (netra-voice-agent), to start or stop the mock stack or its ngrok tunnel, to point Netra at the mocks, or to debug a mock call.
---

# Mock testing with loadlab

Loadlab replaces everything a simulated call talks to, except nva itself:

| Piece | Container | Reached at |
|---|---|---|
| Mock models: OpenAI, Deepgram, Cartesia, Smallest STT/LLM/TTS | `models` | `localhost:8766`, or `<TUNNEL>/<vendor>` |
| Mock custom (websocket) agent | `ws-agent` | `localhost:8765`, or `<TUNNEL>/ws` |
| Mock LiveKit agent | `lk-agent` | registers with a LiveKit server by name |
| Local LiveKit server | `livekit` | `ws://localhost:7880` (this machine only) |
| Gateway + ngrok | `gateway`, `ngrok` | `<TUNNEL>` = `https://<NGROK_DOMAIN>/<PATH_SECRET>` |

Repo: `~/Desktop/KV/Netra/netra-voice-loadlab`. Full reference: `HOW_TO_USE.md` there. Read it before anything
this skill does not cover. Values come from `.env` (copy of `.env.example`). Never print `PATH_SECRET`,
`AGENT_TOKEN`, `NGROK_AUTHTOKEN` or LiveKit secrets in a reply; say `<secret>`.

## Two rules that decide everything

1. **nva only accepts `https://` model base URLs on a public host.** So the caller's (persona's) models always go
   through the tunnel, **even when nva runs locally**. Start the tunnel for every run that uses mock models.
2. **The local LiveKit server is reachable only from this machine.** ngrok carries no WebRTC media (UDP), so an
   nva in a cloud environment cannot join a laptop room. LiveKit calls from the cloud go through a LiveKit Cloud
   project, with the mock agent connecting out to it.

## Step 1: bring the stack up (both modes)

```bash
cd ~/Desktop/KV/Netra/netra-voice-loadlab
docker compose up -d --build                 # first build ~20 min (renders the speech corpus), cached after
docker compose --profile tunnel up -d        # the tunnel
docker compose ps                            # models, ws-agent, gateway, livekit, lk-agent (+ ngrok): Up
curl -s localhost:8766/healthz localhost:8765/healthz localhost:8780/healthz
```

Check the public side: `curl -s -o /dev/null -w "%{http_code}" "$TUNNEL/openai/v1/models"` gives `200`.

If a container fails with "address already in use", an older mock or LiveKit container holds a port
(7880-7882, 8765, 8766, 8780, 4040). Find it with `docker ps` and stop it; ask before removing anything.
Only one ngrok session can run on the free plan: stop any other ngrok first.

## Step 2a: running LOCAL (nva on this machine)

Use this to profile nva on the laptop: nva runs from netra-voice-agent (a local worker container or
`uvicorn`), fed by the local control plane (combat-ai-core) and its MCP server (`netra-local-server`).

- **Caller models:** provider credentials in the *local* Netra, base URLs through the tunnel (Step 3 table).
- **Custom agent:** websocket agent with base URL `ws://localhost:8765/ws?profile=default` and auth token =
  `AGENT_TOKEN`; or the tunnel URL `wss://<NGROK_DOMAIN>/<PATH_SECRET>/ws?profile=default` (no token needed).
- **LiveKit agent:** leave `LIVEKIT_URL`, `LIVEKIT_API_KEY` and `LIVEKIT_API_SECRET` empty in `.env`, so `lk-agent`
  registers with the local server. In Netra: LiveKit agent, base URL `ws://localhost:7880`, agent ref
  `LK_AGENT_NAME` (`loadlab-agent`), key `LOCAL_LIVEKIT_KEY`, secret `LOCAL_LIVEKIT_SECRET` (added in the UI).
- **Measure nva:** `docker stats <nva container>` or the worker's own logs; mock-side timing from the gateway log.

## Step 2b: running CLOUD (nva in dev or another remote environment)

Use this to profile the deployed nva. Its pods reach this laptop only through the tunnel.

- **Caller models:** provider credentials in *that environment's* Netra project, base URLs through the tunnel
  (Step 3 table). These persist across runs as long as `PATH_SECRET` and `NGROK_DOMAIN` do not change.
- **Custom agent:** websocket agent with base URL `wss://<NGROK_DOMAIN>/<PATH_SECRET>/ws?profile=default`. The
  gateway adds the bearer token.
- **LiveKit agent:** put a LiveKit Cloud project in `.env` (`LIVEKIT_URL=wss://<project>.livekit.cloud`,
  `LIVEKIT_API_KEY`, `LIVEKIT_API_SECRET`), set `LK_AGENT_NAME`, then `docker compose up -d lk-agent` and confirm
  `docker compose logs lk-agent | grep "registered worker"` shows the Cloud URL. In Netra: a LiveKit agent with
  that project URL, agent ref = `LK_AGENT_NAME`, and the same key and secret (added in the UI).
  - Only LiveKit room minutes are spent: the agent's models are still the mocks, reached on `localhost`.
  - Do not reuse a name a real agent is registered under on that project, or dispatches split between them.
  - When done, set the `LIVEKIT_*` values back to empty and run `docker compose up -d lk-agent`, so the mock
    leaves the Cloud project.
- **Measure nva:** the environment's Grafana. The useful series are `container_cpu_usage_seconds_total` and
  `container_memory_working_set_bytes` for the worker namespace, summed per pod over the round's window. The
  worker's `call ended:` log lines (Loki) give status, reason, turns and duration per call. An autoscaler may add
  a pod mid-round: exclude its startup CPU if it took no calls.

## Step 3: configure Netra (UI; MCP cannot create credentials)

Provider credentials for the caller's stages. Any API key works; it is never checked.

| Adapter | Stages | Base URL |
|---|---|---|
| `openai` | STT, LLM, TTS | `<TUNNEL>/openai/v1` (`<TUNNEL>/v1` also works) |
| `deepgram` | STT | `<TUNNEL>/deepgram/v1/listen` |
| `deepgram` | TTS | `<TUNNEL>/deepgram/v1/speak` |
| `cartesia` | STT, TTS | `<TUNNEL>/cartesia` |
| `smallest` | STT, TTS | `<TUNNEL>/smallest/waves/v1` |

Then:
- Point a persona's stages at those credentials.
- Pick the speed with the model name:
  - real names (`gpt-4o-mini`, `whisper-1`, `nova-3`, `ink-whisper`, `pulse`, `sonic-2`) get realistic latency;
  - `loadlab-fast` is near-instant, when only nva's own cost matters;
  - `loadlab-short` makes calls end early;
  - `loadlab-long` means the caller never hangs up.

Mock agent behaviour per agent URL, with `?profile=`:
- `default` / `realistic`;
- `minimal`, `no-transcripts`;
- `caller-first`;
- `telephony` (8 kHz) and `hd` (48 kHz).

Overrides go in the same query string: `sr`, `greet`, `events`, `silence`, `tool_p`, `endpoint_ms`. The mock
LiveKit agent's vendors are `LK_AGENT_STT` and `LK_AGENT_TTS` (`openai`, `deepgram`, `cartesia` or `smallest`)
in `.env`; restart `lk-agent` after changing them.

## Step 4: run and watch

Create scenarios, datasets and runs with the environment's Netra MCP server, as usual:
- **local:** `netra-local-server`;
- **dev:** the dev project's server, for example `netra-dev-pranav-testing`.

Start with **one call** to prove the path before a batch. Ask before a big batch: rounds above about 10
concurrent calls can saturate a 2-core worker pod, and anything using real providers costs money.

```bash
docker compose logs -f gateway   # every tunnel request: rt = total time, urt = the mock's own time
docker compose logs -f models    # "no mock for ..." = an endpoint nothing mocks
docker compose logs -f ws-agent  # per call: ended=..., agent_turns, caller_turns, interruptions
docker compose logs -f lk-agent
```

- A large `rt` with a small `urt` means the tunnel was slow, not the mock.
- A custom-agent connect failing with 400 means an unknown `?profile=`; with 401, a missing token on a local URL.
- A LiveKit call ending on `silence` means `lk-agent` is not registered on the server Netra dispatched to, or the
  agent name differs.

## Step 5: clean up

```bash
docker compose --profile tunnel stop ngrok   # always, when not testing: the URL is the only protection
docker compose down                          # the whole stack, when done for the day
```

If `lk-agent` was pointed at a Cloud project, reset `.env` (Step 2b) so it stops answering dispatches there.

## Changing the mocks

Code and tests are in the repo:
- `src/loadlab/models/engine.py` holds the behaviour;
- one module per vendor;
- `src/loadlab/agent/` is the custom agent;
- `livekit-agent/agent.py` is the LiveKit agent.

Gate: `uv run ruff check && uv run pyright && uv run pytest`. The vendor tests use the real LiveKit plugins
pinned to nva's version; bump the pin in `pyproject.toml` and `livekit-agent/Dockerfile` when nva bumps its own.
Rebuild after a change with `docker compose up -d --build`, and keep `HOW_TO_USE.md` in step.
