#!/usr/bin/env bash
# Start the mock agent and the mock models side by side; if either one exits, stop the other and exit with its code,
# so the container's restart policy sees a failure instead of a half-working container.
#
# Env:
#   AUT_PORT (8765), MODELS_PORT (8766)
#   LOADLAB_AUT_TOKEN   optional: the agent then requires `Authorization: Bearer <token>` on the websocket
#   AUT_RECORDS         one JSON line per call (default /data/aut-calls.jsonl; mount /data to keep it)
#   LOADLAB_SAVE_AUDIO  optional: save the persona audio each call receives under this directory
#   CORPUS_DIR          optional: a different corpus (mounted); default the one built into the image
set -euo pipefail

corpus="${CORPUS_DIR:-/corpus}"
aut_args=(aut --corpus "$corpus" --profiles /app/profiles/aut.yaml --host 0.0.0.0 --port "${AUT_PORT:-8765}"
  --records "${AUT_RECORDS:-/data/aut-calls.jsonl}")

loadlab "${aut_args[@]}" &
aut=$!
loadlab providers --corpus "$corpus" --profiles /app/profiles/providers.yaml --host 0.0.0.0 \
  --port "${MODELS_PORT:-8766}" &
models=$!

echo "simulation-mock-services: agent ws://0.0.0.0:${AUT_PORT:-8765}/ws  models http://0.0.0.0:${MODELS_PORT:-8766}/v1"

set +e
wait -n "$aut" "$models"
code=$?
kill "$aut" "$models" 2>/dev/null
wait
exit "$code"
