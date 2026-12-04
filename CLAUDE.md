# netra-voice-loadlab

A mock voice world for testing and profiling nva (`../netra-voice-agent`): mock STT/LLM/TTS vendors, a mock custom
(websocket) agent, a mock LiveKit agent, a local LiveKit server, and one gateway + ngrok tunnel in front.
`HOW_TO_USE.md` is the user guide; keep it current with any change to URLs, env vars, profiles or containers.

## Commands

- Checks: `uv run ruff format . && uv run ruff check . && uv run pyright && uv run pytest` (~30 s).
- Stack: `docker compose up -d --build`; tunnel: `docker compose --profile tunnel up -d`.
- Without Docker: `uv run loadlab models | agent | corpus build` (`--help` on each).

## Layout

- `src/loadlab/models/`: `engine.py` holds all behaviour (what the LLM says, which clip TTS plays, what STT
  hears); `openai_api.py`, `deepgram.py`, `cartesia.py`, `smallest.py` only translate wire formats; `app.py` mounts
  them under `/openai/v1`, `/deepgram`, `/cartesia`, `/smallest/waves/v1`.
- `src/loadlab/agent/`: the custom agent. `call.py` is one call (VAD -> STT -> LLM -> TTS -> paced audio);
  `pipeline.py` calls the models over HTTP as model `loadlab-agent`.
- `livekit-agent/agent.py`: the LiveKit agent; vendor per stage by env.
- `gateway/default.conf.template`, `livekit/livekit.yaml`, `compose.yml`, `docker/Dockerfile`.

## Conventions

- Python 3.13, uv, ruff (line 110), pyright standard. Docstrings and comments say why, briefly.
- A vendor mock must match what the plugin nva uses actually sends and reads: `tests/test_models_vendors.py` drives
  each one with the real LiveKit plugin at nva's pin (`livekit-agents==1.8.11`, also in `livekit-agent/Dockerfile`).
  Bump both pins when nva bumps its own.
- The custom agent speaks Netra's custom websocket vocabulary (`netra-voice-agent/src/protocols/custom.py`).
- Model name `loadlab-agent` means "speak as the agent"; anything else speaks as the caller.
- The mocks must stay much cheaper than what they load: audio is pre-rendered; resampling and MP3 encoding happen
  once per clip and are cached.
- Never commit corpus audio (`corpus-data/`) or `.env`.
