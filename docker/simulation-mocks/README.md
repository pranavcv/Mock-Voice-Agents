# simulation-mock-services

One container with everything a voice simulation needs that would otherwise cost money: a **mock agent under test**
and **mock STT, LLM and TTS**. Turn it up, point Netra at it, and run simulations with no provider keys and no real
agent. It works with both runtimes (the single service and the three services).

```bash
# from the repo root
docker compose -f docker/simulation-mocks/docker-compose.yml up -d --build
# or
docker build -f docker/simulation-mocks/Dockerfile -t simulation-mock-services .
docker run -d --name simulation-mocks -p 8765:8765 -p 8766:8766 simulation-mock-services
```

The first build downloads Mini LibriSpeech (~130 MB) and pre-renders the speech corpus into the image. That takes a
few minutes, and the image is about 1.5 GB. Nothing is mounted or decoded at call time.

## Endpoints

Two ports are enough: everything the persona's pipeline calls is one OpenAI-compatible server, and the agent is one
websocket. Both also serve `GET /healthz` and `GET /metrics` (Prometheus) on their own port.

| Port | What | URL |
|---|---|---|
| 8765 | Mock agent under test (custom websocket, the standard event vocabulary) | `ws://<host>:8765/ws?profile=realistic` |
| 8766 | Mock models (OpenAI-compatible) | `http://<host>:8766/v1`: `/chat/completions`, `/responses`, `/audio/speech`, `/audio/transcriptions`, `/models` |

## Using it in Netra

1. **Provider configuration** (STT, LLM and TTS): adapter **OpenAI**, base URL `http://<host>:8766/v1`, any API
   key (it is not checked). Pick the model per stage:
   - any real name (`gpt-4o-mini`, `whisper-1`, `gpt-4o-mini-tts`) gets typical latency;
   - `loadlab-fast`, `loadlab-slow`, `loadlab-flaky` (2% errors and stalls) and `loadlab-short` (the persona hangs
     up early) are the other profiles;
   - see `profiles/providers.yaml`.
2. **Agent**: a custom websocket agent with URL `ws://<host>:8765/ws?profile=realistic`. The recommended URL for
   realistic CPU cost is `ws://<host>:8765/ws?profile=realistic&silence=fill&events=firehose`: continuous silence
   frames and the full event stream, as real agents send.
   - Profiles: `default`, `realistic`, `minimal`, `firehose`, `telephony` (8 kHz), `hd` (48 kHz), `talkative`,
     `slow`, `chaos`. They are listed in `profiles/aut.yaml`.
   - Per-call overrides as query parameters: `sr`, `greet`, `turns`, `events`, `silence`, `tool_p`, `think_ms`,
     `endpoint_ms`, `frame_ms`, `seed`.
3. Create a dataset with a scenario and trigger a simulation with that agent, from the UI or with MCP
   `netra_trigger_voice_simulation`.

`<host>` must be reachable from where the calls run:

- the worker pod for the single service;
- the bridge for the three services;
- the backend for nothing: it never calls these.

On a machine running Docker, `host.docker.internal` (Docker Desktop) or the host's IP works. In a cluster, run it as
a Deployment with a Service. The backend's SSRF check may refuse private addresses outside local development.

## Options (env)

| Var | Default | |
|---|---|---|
| `AUT_PORT`, `MODELS_PORT` | 8765, 8766 | Ports inside the container |
| `LOADLAB_AUT_TOKEN` | unset | Require `Authorization: Bearer <token>` on the agent websocket (set the same token on the agent in Netra) |
| `AUT_RECORDS` | `/data/aut-calls.jsonl` | One JSON line per call (the compose file keeps `/data` in a volume) |
| `LOADLAB_SAVE_AUDIO` | unset | Save the persona audio each call receives under this directory (for the dropout check) |
| `CORPUS_DIR` | `/corpus` (built in) | Mount and point at a different corpus |

## Sizing

One container handles about 150 concurrent calls at ~0.65 of a core for the agent (measured). The models server is
lighter. It needs no memory or CPU cap; give it its own node if you are measuring something else's CPU.

Audio: Mini LibriSpeech, Panayotov et al. 2015, CC BY 4.0 (https://www.openslr.org/31). For internal testing.
