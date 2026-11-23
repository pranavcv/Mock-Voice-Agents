#!/usr/bin/env bash
# Which system gets the voice simulation calls: set VOICE_SIM_RUNTIME in the backend's .env and restart it.
#   scripts/runtime.sh queue     # the single service (netra-voice-agent) pulls calls from the BullMQ queue
#   scripts/runtime.sh livekit   # the three services (netra-voice-subsystems), one LiveKit room per call
#   scripts/runtime.sh           # show the current setting
# Both systems can stay up at once (scripts/isolated.sh up pair --backend); only the one named here gets new calls.
# Calls already running finish on the system that took them. The backend (../combat-ai-core, feat/voice-sim-queue)
# must be startable locally: apply the LOCAL ONLY stash there first if you rely on it.
set -euo pipefail
cd "$(dirname "$0")/.."
ENV_FILE="${BACKEND_ENV:-../combat-ai-core/.env}"
[[ -f "$ENV_FILE" ]] || { echo "backend env not found: $ENV_FILE" >&2; exit 1; }

current() { grep -E '^VOICE_SIM_RUNTIME=' "$ENV_FILE" | tail -1 | cut -d= -f2 || true; }

case "${1:-}" in
  "") echo "VOICE_SIM_RUNTIME=$(current) in $ENV_FILE" ;;
  queue|livekit)
    if grep -qE '^VOICE_SIM_RUNTIME=' "$ENV_FILE"; then
      sed -i -E "s/^VOICE_SIM_RUNTIME=.*/VOICE_SIM_RUNTIME=$1/" "$ENV_FILE"
    else
      printf '\nVOICE_SIM_RUNTIME=%s\n' "$1" >> "$ENV_FILE"
    fi
    echo "VOICE_SIM_RUNTIME=$1; restarting the backend"
    scripts/backend.sh queue
    log=$(ls -t .isolated/backend-queue-*.log | head -1)
    for _ in $(seq 1 60); do grep -q "Voice simulation runtime:" "$log" && break; sleep 2; done
    grep -o "Voice simulation runtime: [a-z]*" "$log" | tail -1 ;;
  *) echo "usage: $0 [queue|livekit]" >&2; exit 2 ;;
esac
