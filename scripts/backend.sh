#!/usr/bin/env bash
# Switch the local backend on :3002 between the two branches, never losing a log.
#   scripts/backend.sh single   # ../combat-ai-core-single (loadlab-single-service): dispatches the single service
#   scripts/backend.sh multi    # ../combat-ai-core (develop): dispatches the three services
#   scripts/backend.sh queue    # ../combat-ai-core with feat/voice-sim-queue checked out: queues calls for the single service
#   VOICE_SIM_RUNTIME=livekit scripts/backend.sh queue   # the same branch, dispatching the three services instead
#   scripts/backend.sh stop
# The whole subshell is redirected, so no process keeps the caller's stdout open (a pipe into `tail` would hang).
# Each start writes .isolated/backend-<which>-<UTC timestamp>.log (nothing is overwritten) and waits for :3002.
# Pair with `scripts/isolated.sh up single|multi --backend`.
set -euo pipefail
cd "$(dirname "$0")/.."
ROOT=$(pwd)
NETRA=$(dirname "$ROOT")

stop() {
  local pid pgid
  pid=$(ss -ltnpH 'sport = :3002' | grep -oE 'pid=[0-9]+' | head -1 | cut -d= -f2 || true)
  [[ -z "$pid" ]] && return 0
  pgid=$(ps -o pgid= -p "$pid" | tr -d ' ')
  kill -INT -- "-$pgid"
  for _ in $(seq 1 30); do ss -ltnH 'sport = :3002' | grep -q . || { echo "stopped backend (pgid $pgid)"; return 0; }; sleep 1; done
  echo "backend did not stop" >&2; exit 1
}

start() {
  local which=$1 dir log
  log="$ROOT/.isolated/backend-$which-$(date -u +%Y%m%dT%H%M%SZ).log"
  case "$which" in
    single) dir="$NETRA/combat-ai-core-single"
            (cd "$dir" && API_BASE_URL=http://host.docker.internal:3002 VOICE_SIM_WORKER_BASE_URL=http://localhost:18080 \
               exec setsid nohup npm run start:dev) >"$log" 2>&1 </dev/null & disown ;;
    multi)  dir="$NETRA/combat-ai-core"
            (cd "$dir" && exec setsid nohup npm run start:dev) >"$log" 2>&1 </dev/null & disown ;;
    queue)  dir="$NETRA/combat-ai-core"
            [[ "$(git -C "$dir" branch --show-current)" == feat/voice-sim-queue ]] || { echo "check out feat/voice-sim-queue in $dir first" >&2; exit 2; }
            # The worker container reports to the host; the listen room is the isolated LiveKit (devkey).
            (cd "$dir" && API_BASE_URL=http://host.docker.internal:3002 VOICE_SIM_RUNTIME="${VOICE_SIM_RUNTIME:-queue}" \
               LISTEN_LIVEKIT_URL=ws://172.30.0.10:7880 LISTEN_LIVEKIT_API_KEY=devkey \
               exec setsid nohup npm run start:dev) >"$log" 2>&1 </dev/null & disown ;;
    *) echo "usage: $0 single|multi|queue|stop" >&2; exit 2 ;;
  esac
  echo "starting $which backend from $dir ($(git -C "$dir" rev-parse --short HEAD)), log $log"
  for i in $(seq 1 150); do ss -ltnH 'sport = :3002' | grep -q . && { echo "up after $((i * 2))s"; return 0; }; sleep 2; done
  echo "backend did not come up; see $log" >&2; exit 1
}

case "${1:-}" in
  stop) stop ;;
  single|multi|queue) stop; start "$1" ;;
  *) echo "usage: $0 single|multi|queue|stop" >&2; exit 2 ;;
esac
