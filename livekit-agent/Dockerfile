# The mock LiveKit agent (agent.py). livekit-agents is pinned to the worker's (nva's) version, so both ends of a
# call speak the same protocol, and the plugins are the ones nva uses against the same mock vendors.
FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 OPENBLAS_NUM_THREADS=1
RUN pip install "livekit-agents[openai,silero,deepgram,cartesia,smallestai]==1.8.11"

WORKDIR /app
COPY agent.py .
# Fetch model files (silero) into the image so a job never downloads at call time.
RUN python agent.py download-files

ENTRYPOINT ["python", "agent.py"]
CMD ["start"]
