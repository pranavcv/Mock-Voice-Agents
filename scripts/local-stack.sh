#!/usr/bin/env bash
# Bring the local voice-simulation stack up or down, for runs driven by a local combat-ai-core backend.
#
#   scripts/local-stack.sh up        # LiveKit container, nva + bridge + recorder workers, mock AUT, fake OpenAI
#   scripts/local-stack.sh down      # stop the workers and mocks (and the LiveKit container with --all)
#   scripts/local-stack.sh status    # what is running, and whether each worker registered
#   scripts/local-stack.sh restart   # down + up
#   scripts/local-stack.sh logs [nva|bridge|recorder|aut|providers]   # follow one log (default: all)
#
# Not managed here: the backend and frontend (start them yourself), and the backend's Postgres, Redis and
# MinIO containers (combat-ai-core's docker compose). The workers use the backend's Redis, encryption key and
# MinIO bucket, read from the backend's .env; the generated env file is chmod 600 and never printed.
#
# Paths can be overridden with environment variables (defaults assume sibling checkouts):
#   SUBSYSTEMS_DIR  netra-voice-subsystems checkout      (../netra-voice-subsystems)
#   BACKEND_ENV     combat-ai-core .env file             (../combat-ai-core/.env)
#   CORPUS_DIR      built speech corpus                  (./corpus-data)
#   STATE_DIR       pids, logs, generated env            (./.local-stack)
#   BACKEND_URL     where nva posts end-of-call reports  (http://localhost:3002)
#   LIVEKIT_PORT    local livekit-server port            (7880)
#   AUT_PORT / PROVIDERS_PORT                            (18865 / 18866)
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
SUBSYSTEMS_DIR="${SUBSYSTEMS_DIR:-$ROOT/../netra-voice-subsystems}"
BACKEND_ENV="${BACKEND_ENV:-$ROOT/../combat-ai-core/.env}"
CORPUS_DIR="${CORPUS_DIR:-$ROOT/corpus-data}"
STATE_DIR="${STATE_DIR:-$ROOT/.local-stack}"
BACKEND_URL="${BACKEND_URL:-http://localhost:3002}"
LIVEKIT_PORT="${LIVEKIT_PORT:-7880}"
AUT_PORT="${AUT_PORT:-18865}"
PROVIDERS_PORT="${PROVIDERS_PORT:-18866}"
LIVEKIT_CONTAINER="netra-livekit-dev"
# Pinned: the same livekit-server as the staging campaign (RUNBOOK.md). A container from another image is recreated.
LIVEKIT_IMAGE="livekit/livekit-server:v1.13.11"
LIVEKIT_CONFIG="$ROOT/deploy/livekit-local.yaml"

# name:subsystems-folder:script:preload-local-inference (empty = livekit-agents default):PROMETHEUS_PORT
# Metrics ports match deploy/prometheus/targets/workers.json.
WORKERS=("nva:netra-voice-agent:netra-voice-agent::9100" "bridge:netra-bridge:bridge:0:9102"
  "recorder:netra-recorder:recorder:0:9103")
MOCKS=(aut providers)

say() { printf '\033[1m%s\033[0m %s\n' "$1" "${2:-}"; }
die() { printf '\033[31merror:\033[0m %s\n' "$*" >&2; exit 1; }

pid_of() { cat "$STATE_DIR/$1.pid" 2>/dev/null || true; }
alive() { local p; p="$(pid_of "$1")"; [[ -n "$p" ]] && kill -0 "$p" 2>/dev/null; }

# --- environment ------------------------------------------------------------------------------------------------

write_worker_env() {
  [[ -f "$BACKEND_ENV" ]] || die "backend env not found: $BACKEND_ENV (set BACKEND_ENV)"
  mkdir -p "$STATE_DIR"
  (umask 077; python3 -I - "$BACKEND_ENV" "$STATE_DIR/worker.env" "$LIVEKIT_PORT" "$BACKEND_URL" <<'EOF'
import sys
from urllib.parse import quote
src, dst, lk_port, backend = sys.argv[1:5]
env = {}
for line in open(src):
    line = line.strip()
    if line and not line.startswith("#") and "=" in line:
        k, v = line.split("=", 1)
        env[k.strip()] = v.strip().strip('"').strip("'")
key = env.get("PROVIDER_CONFIG_SECRET_KEY") or env.get("COMMON_ENCRYPTION_KEY")
missing = [n for n, v in (("COMMON_ENCRYPTION_KEY", key), ("S3_ACCESS_KEY_ID", env.get("S3_ACCESS_KEY_ID")),
                          ("S3_SECRET_ACCESS_KEY", env.get("S3_SECRET_ACCESS_KEY"))) if not v]
if missing:
    sys.exit(f"backend .env lacks: {', '.join(missing)}")
password = env.get("REDIS_PASSWORD", "")
auth = f":{quote(password, safe='')}@" if password else ""
s3 = env.get("S3_ENDPOINT", "http://localhost:9003").replace("localhost", "127.0.0.1")
out = {
    "LIVEKIT_URL": f"ws://127.0.0.1:{lk_port}",
    "LIVEKIT_API_KEY": env.get("LIVEKIT_API_KEY", "devkey"),
    "LIVEKIT_API_SECRET": env.get("LIVEKIT_API_SECRET", "secret"),
    "COMMON_ENCRYPTION_KEY": key,
    "REDIS_URL": f"redis://{auth}127.0.0.1:{env.get('REDIS_PORT', '6380')}/{env.get('REDIS_DB') or '0'}",
    "NETRA_BACKEND_URL": backend,
    "S3_BUCKET": env.get("VOICE_AUDIO_STORAGE_BUCKET", "dev-bucket"),
    "S3_ENDPOINT_URL": s3,
    "AWS_ACCESS_KEY_ID": env["S3_ACCESS_KEY_ID"],
    "AWS_SECRET_ACCESS_KEY": env["S3_SECRET_ACCESS_KEY"],
    "AWS_DEFAULT_REGION": env.get("S3_REGION", "us-east-1"),
    "NUM_IDLE_PROCESSES": "3",
    "LOG_LEVEL": "INFO",
}
with open(dst, "w") as f:
    for k, v in out.items():
        f.write(f"export {k}='{v}'\n")
EOF
  ) || die "could not build the worker env from $BACKEND_ENV"
}

# --- LiveKit ----------------------------------------------------------------------------------------------------

livekit_up() {
  local state
  state="$(docker inspect -f '{{.State.Running}}' "$LIVEKIT_CONTAINER" 2>/dev/null || echo missing)"
  if [[ "$state" != "missing" && "$(docker inspect -f '{{.Config.Image}}' "$LIVEKIT_CONTAINER")" != "$LIVEKIT_IMAGE" ]]; then
    say "livekit" "container uses another image; recreating it with $LIVEKIT_IMAGE"
    docker rm -f "$LIVEKIT_CONTAINER" >/dev/null
    state=missing
  fi
  if [[ "$state" == "true" ]]; then
    say "livekit" "already running ($LIVEKIT_CONTAINER)"
    return
  fi
  if [[ "$state" == "false" ]] && docker inspect -f '{{range .Mounts}}{{.Destination}} {{end}}' "$LIVEKIT_CONTAINER" | grep -q /etc/livekit.yaml; then
    docker start "$LIVEKIT_CONTAINER" >/dev/null
  else
    [[ "$state" == "false" ]] && docker rm "$LIVEKIT_CONTAINER" >/dev/null
    docker run -d --name "$LIVEKIT_CONTAINER" --restart unless-stopped \
      --add-host host.docker.internal:host-gateway \
      -p "$LIVEKIT_PORT:7880" -p 7881:7881 -p 7882:7882/udp \
      -v "$LIVEKIT_CONFIG:/etc/livekit.yaml:ro" \
      "$LIVEKIT_IMAGE" --dev --config /etc/livekit.yaml --bind 0.0.0.0 >/dev/null
  fi
  for _ in $(seq 1 20); do
    curl -s -o /dev/null "http://127.0.0.1:$LIVEKIT_PORT" && { say "livekit" "up on :$LIVEKIT_PORT (webhooks -> backend :3002)"; return; }
    sleep 0.5
  done
  die "livekit did not come up on :$LIVEKIT_PORT"
}

# --- processes --------------------------------------------------------------------------------------------------

start_proc() {  # name, log, workdir, command...
  local name="$1" log="$2" dir="$3"; shift 3
  if alive "$name"; then say "$name" "already running (pid $(pid_of "$name"))"; return; fi
  # setsid: the process gets its own group, so `down` can stop it together with every job process it forked.
  (cd "$dir" && exec setsid "$@" >"$log" 2>&1 < /dev/null) &
  echo $! >"$STATE_DIR/$name.pid"
}

stop_proc() {  # name
  local name="$1" p
  p="$(pid_of "$name")"
  if [[ -z "$p" ]] || ! kill -0 "$p" 2>/dev/null; then rm -f "$STATE_DIR/$name.pid"; return; fi
  kill -TERM -- "-$p" 2>/dev/null || kill -TERM "$p" 2>/dev/null || true
  for _ in $(seq 1 30); do kill -0 "$p" 2>/dev/null || break; sleep 0.5; done
  if kill -0 "$p" 2>/dev/null; then kill -KILL -- "-$p" 2>/dev/null || kill -KILL "$p" 2>/dev/null || true; fi
  rm -f "$STATE_DIR/$name.pid"
  say "$name" "stopped"
}

workers_up() {
  # shellcheck disable=SC1091
  set -a; source "$STATE_DIR/worker.env"; set +a
  unset VIRTUAL_ENV
  local spec name dir script preload port bin
  local -a envs
  say "subsystems" "$(git -C "$SUBSYSTEMS_DIR" rev-parse --abbrev-ref HEAD) @ $(git -C "$SUBSYSTEMS_DIR" rev-parse --short HEAD)"
  for spec in "${WORKERS[@]}"; do
    IFS=: read -r name dir script preload port <<<"$spec"
    alive "$name" && { say "$name" "already running (pid $(pid_of "$name"))"; continue; }
    # Always sync to the lockfile, so a worker never runs dependencies older than the checked-out code.
    (cd "$SUBSYSTEMS_DIR/$dir" && uv sync -q --frozen) || die "uv sync failed in $SUBSYSTEMS_DIR/$dir"
    bin="$SUBSYSTEMS_DIR/$dir/.venv/bin/$script"
    envs=(PROMETHEUS_PORT="$port")
    # Same as the bridge and recorder images: they use no VAD, so skip preloading ~400 MiB of models.
    [[ -n "$preload" ]] && envs+=(LIVEKIT_AGENTS_PRELOAD_LOCAL_INFERENCE="$preload")
    start_proc "$name" "$STATE_DIR/$name.log" "$SUBSYSTEMS_DIR/$dir" env "${envs[@]}" "$bin" dev
  done
}

mocks_up() {
  [[ -f "$CORPUS_DIR/manifest.json" ]] || die "no corpus at $CORPUS_DIR (build one: loadlab corpus build ..., see README)"
  local bin="$ROOT/.venv/bin/loadlab"
  [[ -x "$bin" ]] || { say "loadlab" "installing dependencies (uv sync)"; (cd "$ROOT" && env -u VIRTUAL_ENV uv sync -q); }
  # A distinct executable name per mock, so per-process tools (Netdata's apps groups, top) tell them apart.
  mkdir -p "$STATE_DIR/bin"
  ln -sf "$bin" "$STATE_DIR/bin/loadlab-aut"
  ln -sf "$bin" "$STATE_DIR/bin/loadlab-openai"
  start_proc aut "$STATE_DIR/aut.log" "$ROOT" "$STATE_DIR/bin/loadlab-aut" aut --corpus "$CORPUS_DIR" \
    --profiles profiles/aut.yaml --port "$AUT_PORT" --records "$STATE_DIR/aut-calls.jsonl"
  start_proc providers "$STATE_DIR/providers.log" "$ROOT" "$STATE_DIR/bin/loadlab-openai" providers \
    --corpus "$CORPUS_DIR" --profiles profiles/providers.yaml --port "$PROVIDERS_PORT"
}

wait_ready() {
  local spec name deadline=$((SECONDS + 60))
  for spec in "${WORKERS[@]}"; do
    name="${spec%%:*}"
    until grep -q "registered worker" "$STATE_DIR/$name.log" 2>/dev/null; do
      alive "$name" || die "$name exited during startup; see $STATE_DIR/$name.log"
      (( SECONDS < deadline )) || die "$name did not register within 60 s; see $STATE_DIR/$name.log"
      sleep 1
    done
  done
  for port in "$AUT_PORT" "$PROVIDERS_PORT"; do
    until curl -sf "http://127.0.0.1:$port/healthz" >/dev/null; do
      (( SECONDS < deadline )) || die "mock on :$port did not become healthy; see $STATE_DIR/*.log"
      sleep 1
    done
  done
}

# --- commands ---------------------------------------------------------------------------------------------------

cmd_up() {
  command -v docker >/dev/null || die "docker is required"
  mkdir -p "$STATE_DIR"
  write_worker_env
  livekit_up
  mocks_up
  workers_up
  say "waiting" "for workers to register and mocks to answer..."
  wait_ready
  cmd_status
  cat <<EOF

Ready. In the backend UI:
  provider  adapter openai, base URL http://127.0.0.1:$PROVIDERS_PORT/v1, any API key
  agent     voice, websocket, ws://127.0.0.1:$AUT_PORT/ws?profile=realistic  (profiles: profiles/aut.yaml)
Logs: $STATE_DIR/*.log   Mock call records: $STATE_DIR/aut-calls.jsonl
EOF
}

cmd_down() {
  local spec
  for spec in "${WORKERS[@]}"; do stop_proc "${spec%%:*}"; done
  for name in "${MOCKS[@]}"; do stop_proc "$name"; done
  if [[ "${1:-}" == "--all" ]]; then
    docker stop "$LIVEKIT_CONTAINER" >/dev/null 2>&1 && say "livekit" "stopped" || true
  else
    say "livekit" "left running (use 'down --all' to stop it too)"
  fi
}

cmd_status() {
  local spec name state
  state="$(docker inspect -f '{{.State.Status}}' "$LIVEKIT_CONTAINER" 2>/dev/null || echo missing)"
  printf '  %-10s %s (%s)\n' livekit "$state" "$(docker inspect -f '{{.Config.Image}}' "$LIVEKIT_CONTAINER" 2>/dev/null)"
  printf '  %-10s %s @ %s\n' subsystems "$(git -C "$SUBSYSTEMS_DIR" rev-parse --abbrev-ref HEAD)" \
    "$(git -C "$SUBSYSTEMS_DIR" rev-parse --short HEAD)"
  for spec in "${WORKERS[@]}"; do
    name="${spec%%:*}"
    if alive "$name"; then
      grep -q "registered worker" "$STATE_DIR/$name.log" 2>/dev/null && state="running, registered" || state="running, not registered yet"
      curl -sf -o /dev/null -m 2 "http://127.0.0.1:${spec##*:}/metrics" && state+=", metrics :${spec##*:}" \
        || state+=", no metrics on :${spec##*:}"
      printf '  %-10s %s (pid %s)\n' "$name" "$state" "$(pid_of "$name")"
    else
      printf '  %-10s %s\n' "$name" "stopped"
    fi
  done
  for name in "${MOCKS[@]}"; do
    local port=$AUT_PORT; [[ "$name" == providers ]] && port=$PROVIDERS_PORT
    if alive "$name" && curl -sf "http://127.0.0.1:$port/healthz" >/dev/null; then
      printf '  %-10s %s\n' "$name" "running on :$port (pid $(pid_of "$name"))"
    else
      printf '  %-10s %s\n' "$name" "stopped"
    fi
  done
  curl -s -o /dev/null -m 2 "$BACKEND_URL" && printf '  %-10s %s\n' backend "reachable at $BACKEND_URL" \
    || printf '  %-10s %s\n' backend "not reachable at $BACKEND_URL (start it yourself)"
}

cmd_logs() {
  mkdir -p "$STATE_DIR"
  if [[ -n "${1:-}" ]]; then tail -n 50 -F "$STATE_DIR/$1.log"; else tail -n 20 -F "$STATE_DIR"/*.log; fi
}

case "${1:-}" in
  up) cmd_up ;;
  down) cmd_down "${2:-}" ;;
  restart) cmd_down; cmd_up ;;
  status) cmd_status ;;
  logs) cmd_logs "${2:-}" ;;
  *) sed -n '2,9p' "$0" | sed 's/^# \{0,1\}//'; exit 1 ;;
esac
