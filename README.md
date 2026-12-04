# netra-voice-loadlab

A mock voice world for testing and profiling Netra's voice simulation worker (nva) without paid providers or real
agents: mock STT/LLM/TTS for OpenAI, Deepgram, Cartesia and Smallest AI on their real wire protocols, a mock custom
(websocket) agent, a mock LiveKit agent, a local LiveKit server, and one gateway + ngrok tunnel in front of it all.

```bash
cp .env.example .env    # fill it in
docker compose up -d --build
docker compose --profile tunnel up -d
```

Everything else, including how to point Netra at it, is in [HOW_TO_USE.md](HOW_TO_USE.md).

Corpus: Mini LibriSpeech (Panayotov et al., ICASSP 2015, https://www.openslr.org/31, CC BY 4.0), built into the image.
