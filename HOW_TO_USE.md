# How to use the loadlab mock stack

Loadlab is a mock voice world for testing and profiling **nva** (netra-voice-agent): every vendor and agent a
simulated call touches is replaced by a mock that speaks the real vendor's protocol, so a run costs nothing and
behaves like production. Scenarios, personas and runs are created in Netra (UI or MCP) as usual; loadlab only
supplies the far ends.

## What is in it

| # | Component | Container | Port (this machine) | What it is |
|---|---|---|---|---|
| 1 | Mock models | `models` | `127.0.0.1:8766` | STT, LLM and TTS of OpenAI, Deepgram, Cartesia and Smallest AI, on their real wire protocols |
| 2 | Local LiveKit server | `livekit` | host `7880` (signal), `7881/tcp`, `7882/udp` (media) | For LiveKit calls where nva and the agent both run here |
| 3 | Mock custom agent | `ws-agent` | `127.0.0.1:8765` | A voice agent on Netra's custom websocket protocol |
| 4 | Mock LiveKit agent | `lk-agent` | none (it dials out) | A LiveKit pipeline agent, dispatched by name |
| 5 | Gateway + tunnel | `gateway`, `ngrok` | `127.0.0.1:8780`, inspector `127.0.0.1:4040` | One public URL for everything, routed by path |

Both agents are built like real ones: they hear through the mock STT, think with the mock LLM and speak with the
mock TTS, all over the network. So the models service carries the agents' load as well as nva's.

```
 nva (local or dev)                                     this machine
 ──────────────────                                     ─────────────────────────────────────────────────
 caller STT/LLM/TTS ── https://<domain>/<secret>/<vendor> ──► ngrok ─► gateway ─► models ◄── ws-agent
 custom agent call  ── wss://<domain>/<secret>/ws ──────────► ngrok ─► gateway ─► ws-agent       ▲
 LiveKit agent call ── LiveKit (local server, or Cloud) ◄────────────────────────── lk-agent ─────┘
```

## Set up once

```bash
cp .env.example .env          # then fill it in (below)
docker compose up -d --build  # first build renders the speech corpus: ~20 minutes, cached after that
docker compose ps             # models, ws-agent, gateway, livekit, lk-agent: all running
curl -s localhost:8766/healthz localhost:8765/healthz localhost:8780/healthz
```

`.env`:

| Variable | What to put |
|---|---|
| `PATH_SECRET` | A long random string (`openssl rand -hex 12`). It is the only thing protecting the public URL. Changing it changes every URL configured in Netra. |
| `AGENT_TOKEN` | Any random string. The mock custom agent requires it; the gateway adds it, so Netra never needs it. |
| `NGROK_AUTHTOKEN`, `NGROK_DOMAIN` | From dashboard.ngrok.com. The domain is your static `*.ngrok-free.dev` (or paid) domain. |
| `LIVEKIT_URL`, `LIVEKIT_API_KEY`, `LIVEKIT_API_SECRET` | Empty for the local LiveKit server. A LiveKit Cloud project's for dev runs (see below). |
| `LK_AGENT_NAME` | The mock LiveKit agent's dispatch name (`loadlab-agent`). |
| `LK_AGENT_STT`, `LK_AGENT_TTS` | Which vendor the LiveKit agent uses: `openai`, `deepgram`, `cartesia` or `smallest`. |
| `LK_AGENT_SPEAK_FIRST` | `agent` (it greets) or `caller`. |
| `LOADLAB_VENDORS` | Vendors the models service serves (default all four). |

## Expose it (the tunnel)

nva only accepts `https://` model URLs on a public host, so **even a local nva needs the tunnel** for its caller's
STT/LLM/TTS.

```bash
docker compose --profile tunnel up -d     # start
docker compose --profile tunnel stop ngrok  # stop when not testing: the URL is the only protection
```

Free ngrok gives one tunnel, so the gateway puts everything behind one origin, routed by path:

| Path under `https://<NGROK_DOMAIN>/<PATH_SECRET>` | Goes to |
|---|---|
| `/openai/v1/...` (also `/v1/...`) | models: OpenAI |
| `/deepgram/v1/listen`, `/deepgram/v1/speak` | models: Deepgram |
| `/cartesia/...` | models: Cartesia |
| `/smallest/waves/v1/...` | models: Smallest AI |
| `/ws` | ws-agent (bearer token added) |

The LiveKit server is **not** reachable through ngrok: its audio needs UDP (or a raw TCP port), which ngrok does
not carry. See "LiveKit calls" below.

## Configure Netra

### The caller's (persona's) models: provider credentials

Add a provider credential per vendor in Netra (Settings → providers; MCP cannot create credentials). Any API key
works; it is never checked. Base URLs, with `B = https://<NGROK_DOMAIN>/<PATH_SECRET>`:

| Adapter | Stages | Base URL |
|---|---|---|
| `openai` | STT, LLM, TTS | `B/openai/v1` (`B/v1` also works) |
| `deepgram` | STT | `B/deepgram/v1/listen` (Deepgram takes the full endpoint) |
| `deepgram` | TTS | `B/deepgram/v1/speak` |
| `cartesia` | STT, TTS | `B/cartesia` |
| `smallest` | STT, TTS | `B/smallest/waves/v1` |

Then point a persona's stages at those credentials. Model names are passed through: real ones (`gpt-4o-mini`,
`whisper-1`, `nova-3`, `ink-whisper`, `pulse`, `sonic-2`, ...) get realistic latency; see "Speed profiles" for
others.

### The agent under test

- **Custom websocket agent:** provider `websocket`, base URL `wss://<NGROK_DOMAIN>/<PATH_SECRET>/ws?profile=default`
  (a local nva can use `ws://localhost:8765/ws?profile=default`, with auth token = `AGENT_TOKEN`).
- **LiveKit agent:** provider `livekit`, base URL = the LiveKit server `lk-agent` is registered on, agent ref =
  `LK_AGENT_NAME`, and that server's API key and secret (added in the UI).

## LiveKit calls

- **Local nva:** leave `LIVEKIT_*` empty. The agent registers with the local server; in Netra use
  `ws://localhost:7880`, key `LOCAL_LIVEKIT_KEY`, secret `LOCAL_LIVEKIT_SECRET`.
- **nva in dev:** dev pods cannot reach this machine's LiveKit, so use a LiveKit Cloud project as the meeting
  point: set `LIVEKIT_URL` (`wss://<project>.livekit.cloud`), `LIVEKIT_API_KEY` and `LIVEKIT_API_SECRET` in `.env`,
  then `docker compose up -d lk-agent`. In Netra use the same URL, key and secret. Only LiveKit room minutes are
  spent: the agent's models are still the mocks (it reaches them on `localhost`).

Check it registered: `docker compose logs lk-agent | grep "registered worker"`.

## How the mocks behave

- **Two voices.** LLM requests for model `loadlab-agent` (what both mock agents send) answer with agent lines in
  the agent's voice; every other model answers as the caller. Lines are real recorded speech (Mini LibriSpeech),
  so VADs and STTs downstream see real speech.
- **STT hears what TTS said.** Every line the LLM says, or a TTS speaks, is remembered for two minutes; an STT
  segment of about the same length returns that line, once. With many calls at once two lines of similar length
  can occasionally swap, and a segment matching nothing gets a corpus line of its length.
- **The caller hangs up.** After 6 caller turns, when nva offers its `end_call` tool, each reply ends the call
  with probability 0.15 (goal achieved 60% of the time). The mock agents hang up the same way.
- **Speed profiles** (`profiles/models.yaml`), picked by model name: `default` (realistic: LLM first token ~450 ms,
  TTS first byte ~200 ms, STT ~150 ms), `loadlab-fast` (as fast as possible, when only nva's own cost matters),
  `loadlab-short` (calls end early), `loadlab-long` (the caller never hangs up).
- **Mock agent profiles** (`profiles/agent.yaml`), picked with `?profile=`: `default`/`realistic`, `minimal`
  (audio + final transcripts only), `no-transcripts`, `caller-first`, `telephony` (8 kHz, silence frames), `hd`
  (48 kHz), `no-started` (no `call.started`: nva assumes 16 kHz and starts the call at the first audio frame).
  Query parameters override per call: `sr`, `greet`, `started`, `events`, `silence`, `tool_p`, `endpoint_ms`.

## Watching a run

```bash
docker compose logs -f gateway    # every request through the tunnel: rt = total, urt = the mock's own time
docker compose logs -f models     # "no mock for ..." = a call to an endpoint nothing mocks
docker compose logs -f ws-agent   # one line per call: how it ended, turns, interruptions
docker compose logs -f lk-agent
```

A large `rt` with a small `urt` means the tunnel, not the mock, was slow.

## Development

```bash
uv sync
uv run ruff check && uv run pyright && uv run pytest   # ~30 s; tests use a synthetic corpus
uv run loadlab models     # without Docker (needs corpus-data/, below)
uv run loadlab agent
uv run loadlab corpus build --source librispeech --input raw/LibriSpeech --out corpus-data   # needs ffmpeg
```

The vendor tests drive each mock with the real LiveKit plugins pinned to nva's version (`livekit-agents==1.8.11`):
when nva upgrades, bump the pin here (pyproject and `livekit-agent/Dockerfile`) and rerun the tests.

Code map: `src/loadlab/models/` (`engine.py` is the shared behaviour, one module per vendor), `src/loadlab/agent/`
(the custom agent), `livekit-agent/agent.py`, `gateway/`, `livekit/`, `compose.yml`.

## Troubleshooting

| Symptom | Cause |
|---|---|
| A container will not start: "address already in use" | Something else holds 7880-7882, 8765, 8766, 8780 or 4040 (an older mock or LiveKit container): stop it. |
| nva rejects a model base URL | It must be `https://` on a public host: use the tunnel URL, not `localhost`. |
| Every custom-agent call fails to connect | Wrong `PATH_SECRET` in the URL, the tunnel is down, or an unknown `?profile=` (the agent answers 400). |
| A LiveKit call ends on silence | `lk-agent` is not registered on the server Netra dispatches to (check its log), or the agent name differs. |
| ngrok exits at once | Bad `NGROK_AUTHTOKEN`, or `NGROK_DOMAIN` is not your domain. Another ngrok session elsewhere also stops it (free plan: one). |
