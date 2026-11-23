#!/usr/bin/env bash
# The isolated test environment (deploy/isolated/compose.yml): the same CPUs and memory for both systems, one at a time.
#
#   scripts/isolated.sh build [multi|single|mocks|all]   build images from the checked-out commits (refuses dirty trees)
#   scripts/isolated.sh up multi|single                  start the infra and that system (stops the other one)
#   scripts/isolated.sh up multi|single --backend       same, but a local combat-ai-core (:3002) dispatches (UI runs)
#   scripts/isolated.sh up pair --backend               BOTH systems at once, 2 cores + 3 GiB each; the backend's
#                                                        VOICE_SIM_RUNTIME (scripts/runtime.sh) picks which gets calls
#   scripts/isolated.sh limits                           re-apply the memory limits of the two system slices
#   scripts/isolated.sh record start <label> | stop      record resources + the mock's per-call records (UI runs)
#   scripts/isolated.sh status                           what runs, which commit, which CPUs and memory
#   scripts/isolated.sh drive multi|single <label> [loadlab drive options...]   e.g. --steps 1,2 --hold 120
#     (PROFILE=<mock AUT profile> picks the agent, default realistic; BASELINE_S idle seconds before the first call)
#   scripts/isolated.sh down [--all]                     stop the system under test (--all: the infra too)
#
# CPU split (logical CPUs; 6 cores x 2 threads, so CPU n and n+6 share a core): the system under test gets whole cores
# 0-2 (SUT_CPUS=0-2,6-8), everything else (mocks, LiveKit, Redis, MinIO, monitoring, the driver) cores 3-5. Other
# processes on this machine (IDE, browser, backend) are not pinned and can still land on the SUT cores: close what
# you can before a measured run. Memory: SUT_MEM_TOTAL for the single service, split 50/25/25 over nva, bridge and
# recorder for the three services.
#
# Pair layout (`up pair`): single service on cores 0-1 (0-1,6-7), three services on cores 2-3 (2-3,8-9), infra on
# cores 4-5 (4-5,10-11); 3 GiB per system (PAIR_SINGLE_CPUS, PAIR_MULTI_CPUS, PAIR_INFRA_CPUS, PAIR_MEM override).
# Each system is a systemd slice (loadlabsingle.slice, loadlabthree.slice) whose memory.max is the system's budget:
# the three services share theirs as the single service's processes do. Graphs: Grafana http://127.0.0.1:13000
# ("Systems: CPU and memory", no login needed to view).
#
# Images are tagged with each repo's commit, and `drive` writes the tags, CPU sets and limits into the run's
# manifest.json, so every result says exactly what was tested. Secrets are generated once into .isolated/env.
# Outputs: out/iso/<label>-<timestamp>/ (git-ignored). Prometheus http://127.0.0.1:19090, Grafana :13000 (admin,
# GRAFANA_PASSWORD in .isolated/env).
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
COMPOSE_FILE="$ROOT/deploy/isolated/compose.yml"
BACKEND_COMPOSE_FILE="$ROOT/deploy/isolated/compose.backend.yml"
STATE_DIR="$ROOT/.isolated"
BACKEND_ENV="${BACKEND_ENV:-$ROOT/../combat-ai-core/.env}"
export SUBSYSTEMS_DIR="${SUBSYSTEMS_DIR:-$(cd "$ROOT/../netra-voice-subsystems" && pwd)}"
export SINGLE_DIR="${SINGLE_DIR:-$(cd "$ROOT/../netra-voice-agent" && pwd)}"
export CORPUS_DIR="${CORPUS_DIR:-$ROOT/corpus-data}"
export RUN_DIR="$ROOT/out/iso"
export SUT_CPUS="${SUT_CPUS:-0-2,6-8}"
export INFRA_CPUS="${INFRA_CPUS:-3-5,9-11}"
export SUT_MEM_TOTAL="${SUT_MEM_TOTAL:-6g}"
# One system at a time (default): both on SUT_CPUS. `up pair` writes its own layout into .isolated/layout.
export SINGLE_CPUS="${SINGLE_CPUS:-$SUT_CPUS}" MULTI_CPUS="${MULTI_CPUS:-$SUT_CPUS}"
export SINGLE_MEM="${SINGLE_MEM:-$SUT_MEM_TOTAL}" MULTI_MEM="${MULTI_MEM:-$SUT_MEM_TOTAL}"
SLICE_SINGLE=loadlabsingle.slice SLICE_MULTI=loadlabthree.slice
export WARM_CALLS="${WARM_CALLS:-2}"
export SINK_PORT=8091
export HOST_UID HOST_GID
HOST_UID="$(id -u)"; HOST_GID="$(id -g)"
MULTI=(nva bridge recorder)
SINGLE=(single)

say() { printf '\033[1m%s\033[0m %s\n' "$1" "${2:-}"; }
die() { printf '\033[31merror:\033[0m %s\n' "$*" >&2; exit 1; }

# --- configuration ----------------------------------------------------------------------------------------------

secrets_env() {
  mkdir -p "$STATE_DIR"
  if [[ ! -f "$STATE_DIR/env" ]]; then
    (umask 077; {
      echo "LIVEKIT_API_SECRET=$(openssl rand -hex 24)"
      echo "COMMON_ENCRYPTION_KEY=$(openssl rand -hex 32)"
      echo "MINIO_PASSWORD=$(openssl rand -hex 16)"
      echo "GRAFANA_PASSWORD=$(openssl rand -hex 8)"
    } >"$STATE_DIR/env")
  fi
  set -a; source "$STATE_DIR/env"; set +a
  if [[ "$(mode)" == backend ]]; then
    [[ -f "$BACKEND_ENV" ]] || die "backend env not found: $BACKEND_ENV (set BACKEND_ENV)"
    local generated; generated="$(python3 -I "$ROOT/scripts/backend_env.py" "$BACKEND_ENV")" || die "backend env unusable"
    eval "$generated"
  fi
  return 0
}

mode() { cat "$STATE_DIR/mode" 2>/dev/null || echo driver; }

layout() { [[ -f "$STATE_DIR/layout" ]] && echo pair || echo one; }

load_layout() {  # the pair layout's CPU sets and memory, once `up pair` has written them
  [[ -f "$STATE_DIR/layout" ]] && { set -a; source "$STATE_DIR/layout"; set +a; }
  return 0
}

to_bytes() {  # 3g / 3072m -> bytes
  case "$1" in
    *g|*G) echo $(( ${1%[gG]} * 1024 * 1024 * 1024 )) ;;
    *m|*M) echo $(( ${1%[mM]} * 1024 * 1024 )) ;;
    *) die "memory must end in g or m: $1" ;;
  esac
}

cmd_limits() {  # memory.max (and no swap) on each system slice: the system's whole budget
  load_layout
  local single multi
  single="$(to_bytes "$SINGLE_MEM")"; multi="$(to_bytes "$MULTI_MEM")"
  # The slices belong to systemd and need root to change: a throwaway privileged container writes them.
  docker run --rm --privileged -v /sys/fs/cgroup:/sys/fs/cgroup alpine:3.20 sh -ec "
    for pair in $SLICE_SINGLE=$single $SLICE_MULTI=$multi; do
      d=/sys/fs/cgroup/\${pair%%=*}; [ -d \$d ] || continue
      echo \${pair#*=} > \$d/memory.max; echo 0 > \$d/memory.swap.max
    done" >/dev/null
  local sl
  for sl in "$SLICE_SINGLE" "$SLICE_MULTI"; do
    [[ -d "/sys/fs/cgroup/$sl" ]] && say "limit" "$sl memory.max $(( $(cat "/sys/fs/cgroup/$sl/memory.max") / 1048576 )) MiB"
  done
  return 0
}

mem_split() {  # SUT_MEM_TOTAL (e.g. 6g, 6144m) -> NVA_MEM / BRIDGE_MEM / RECORDER_MEM in MiB, 50/25/25
  local total="$SUT_MEM_TOTAL" mib
  case "$total" in
    *g|*G) mib=$(( ${total%[gG]} * 1024 )) ;;
    *m|*M) mib=${total%[mM]} ;;
    *) die "SUT_MEM_TOTAL must end in g or m: $total" ;;
  esac
  export NVA_MEM="$(( mib / 2 ))m" BRIDGE_MEM="$(( mib / 4 ))m" RECORDER_MEM="$(( mib - mib / 2 - mib / 4 ))m"
  # Pair layout: each of the three services may grow to the system's whole budget; its slice caps their sum.
  if [[ -f "$STATE_DIR/layout" ]]; then export NVA_MEM="$MULTI_MEM" BRIDGE_MEM="$MULTI_MEM" RECORDER_MEM="$MULTI_MEM"; fi
  return 0
}

rev_of() {  # repo dir, path inside it -> short commit; refuses uncommitted changes to tracked files there
  local dir="$1" path="${2:-.}"
  if [[ -n "$(git -C "$dir" status --porcelain --untracked-files=no -- "$path")" && -z "${ALLOW_DIRTY:-}" ]]; then
    die "$dir/$path has uncommitted changes: commit them (or ALLOW_DIRTY=1 to tag the image <commit>-dirty)"
  fi
  local rev; rev="$(git -C "$dir" rev-parse --short=10 HEAD)"
  [[ -n "$(git -C "$dir" status --porcelain --untracked-files=no -- "$path")" ]] && rev="$rev-dirty"
  echo "$rev"
}

revs() {
  export LOADLAB_REV SUBSYSTEMS_REV SINGLE_REV
  LOADLAB_REV="$(rev_of "$ROOT" .)"
  SUBSYSTEMS_REV="$(rev_of "$SUBSYSTEMS_DIR" .)"
  SINGLE_REV="$(rev_of "$SINGLE_DIR" .)"
}

dc() {
  if [[ "$(mode)" == backend ]]; then docker compose -f "$COMPOSE_FILE" -f "$BACKEND_COMPOSE_FILE" "$@"
  else docker compose -f "$COMPOSE_FILE" "$@"; fi
}

# --- commands ---------------------------------------------------------------------------------------------------

cmd_build() {
  local what="${1:-all}"
  load_layout; secrets_env; mem_split; revs
  case "$what" in
    mocks) dc build mock-aut ;;
    multi) say "build" "three services @ $(git -C "$SUBSYSTEMS_DIR" rev-parse --abbrev-ref HEAD) $SUBSYSTEMS_REV"
           dc --profile multi build "${MULTI[@]}" ;;
    single) say "build" "single service @ $(git -C "$SINGLE_DIR" rev-parse --abbrev-ref HEAD) $SINGLE_REV"
            dc --profile single build "${SINGLE[@]}" ;;
    all) cmd_build mocks; cmd_build multi; cmd_build single ;;
    *) die "build what? multi | single | mocks | all" ;;
  esac
}

image_missing() { ! docker image inspect "$1" >/dev/null 2>&1; }

ensure_images() {  # system
  image_missing "netra-voice-loadlab:$LOADLAB_REV" && cmd_build mocks
  if [[ "$1" == multi ]]; then
    image_missing "loadlab-sut/nva:$SUBSYSTEMS_REV" && cmd_build multi
  else
    image_missing "loadlab-sut/single:$SINGLE_REV" && cmd_build single
  fi
  return 0
}

ensure_bucket() {
  (cd "$ROOT" && env -u VIRTUAL_ENV uv run -q python -I -c '
import sys, boto3
s3 = boto3.client("s3", endpoint_url="http://127.0.0.1:19000", aws_access_key_id="loadlab",
                  aws_secret_access_key=sys.argv[1], region_name="us-east-1")
if "recordings" not in [b["Name"] for b in s3.list_buckets().get("Buckets", [])]:
    s3.create_bucket(Bucket="recordings")
' "$MINIO_PASSWORD")
}

wait_for() {  # description, seconds, command...
  local what="$1" limit="$2"; shift 2
  local deadline=$((SECONDS + limit))
  until "$@" >/dev/null 2>&1; do
    (( SECONDS < deadline )) || die "$what not ready after ${limit}s (scripts/isolated.sh status; docker compose logs)"
    sleep 1
  done
}

registered() { dc logs "$1" 2>/dev/null | grep -q "registered worker"; }

cmd_up() {
  local system="${1:-}" flag="${2:-}"
  [[ "$system" == multi || "$system" == single || "$system" == pair ]] || die "up multi | up single | up pair"
  [[ -f "$STATE_DIR/recording" ]] && die "a recording is running: scripts/isolated.sh record stop first"
  mkdir -p "$STATE_DIR"
  if [[ "$flag" == --backend ]]; then
    # The single service needs a backend that still dispatches to it: combat-ai-core `loadlab-single-service`,
    # started with VOICE_SIM_WORKER_BASE_URL=http://localhost:18080 and API_BASE_URL=http://host.docker.internal:3002
    # (its callback URL; `localhost` is the container itself). Both use the backend's provider-config key.
    curl -s -o /dev/null -m 3 http://127.0.0.1:3002 || die "no backend on :3002"
    echo backend > "$STATE_DIR/mode"
  else
    echo driver > "$STATE_DIR/mode"
  fi
  if [[ "$system" == pair ]]; then
    [[ "$flag" == --backend ]] || die "up pair needs --backend: the backend's VOICE_SIM_RUNTIME decides which system gets calls"
    (umask 077; {
      echo "SINGLE_CPUS=${PAIR_SINGLE_CPUS:-0-1,6-7}"
      echo "MULTI_CPUS=${PAIR_MULTI_CPUS:-2-3,8-9}"
      echo "INFRA_CPUS=${PAIR_INFRA_CPUS:-4-5,10-11}"
      echo "SINGLE_MEM=${PAIR_MEM:-3g}"
      echo "MULTI_MEM=${PAIR_MEM:-3g}"
    } > "$STATE_DIR/layout")
  else
    rm -f "$STATE_DIR/layout"
  fi
  load_layout; secrets_env; mem_split; revs
  [[ -f "$CORPUS_DIR/manifest.json" ]] || die "no corpus at $CORPUS_DIR"
  mkdir -p "$RUN_DIR"
  local local_status; local_status="$("$ROOT/scripts/local-stack.sh" status 2>/dev/null || true)"
  if grep -qE '^  (nva|bridge|recorder|aut|providers|livekit) +running' <<<"$local_status"; then
    say "local stack" "stopping it: it would compete for CPU"
    "$ROOT/scripts/local-stack.sh" down --all >/dev/null
  fi
  if [[ "$system" == pair ]]; then ensure_images multi; ensure_images single
  else ensure_images "$system"; fi
  if [[ "$system" == multi ]]; then dc --profile single stop "${SINGLE[@]}" 2>/dev/null || true
  elif [[ "$system" == single ]]; then dc --profile multi stop "${MULTI[@]}" 2>/dev/null || true; fi
  [[ "$(mode)" == backend ]] && say "mode" "backend: combat-ai-core :3002 dispatches; LiveKit on :7880 with its keys"
  say "infra" "livekit, redis, minio, mocks, monitoring on CPUs $INFRA_CPUS"
  dc up -d --no-build --remove-orphans livekit redis minio mock-aut fake-openai prometheus grafana cgroups
  wait_for "minio" 60 curl -sf http://127.0.0.1:19000/minio/health/live
  ensure_bucket
  if [[ "$system" == multi || "$system" == pair ]]; then
    say "sut" "three services @ $SUBSYSTEMS_REV on CPUs $MULTI_CPUS (slice $SLICE_MULTI $MULTI_MEM)"
    dc --profile multi up -d --no-build --force-recreate "${MULTI[@]}"
  fi
  if [[ "$system" == single || "$system" == pair ]]; then
    say "sut" "single service @ $SINGLE_REV on CPUs $SINGLE_CPUS (slice $SLICE_SINGLE $SINGLE_MEM)"
    dc --profile single up -d --no-build --force-recreate single
  fi
  cmd_limits
  if [[ "$system" == multi || "$system" == pair ]]; then
    for s in "${MULTI[@]}"; do wait_for "$s" 90 registered "$s"; done
  fi
  if [[ "$system" == single || "$system" == pair ]]; then
    wait_for "single service" 120 curl -sf http://127.0.0.1:18080/healthz
  fi
  cmd_status
}

cmd_down() {
  load_layout; secrets_env; mem_split; revs
  dc --profile multi --profile single stop "${MULTI[@]}" "${SINGLE[@]}" 2>/dev/null || true
  [[ "${1:-}" == "--all" ]] && dc --profile multi --profile single down
  say "down" "${1:-system under test only}"
}

backend_runtime() {  # the backend's VOICE_SIM_RUNTIME (.env), as `queue` (single) or `livekit` (three services)
  local v; v="$(grep -E '^VOICE_SIM_RUNTIME=' "$BACKEND_ENV" 2>/dev/null | tail -1 | cut -d= -f2 | tr -d '"' | tr -d "'")"
  [[ "$v" == livekit ]] && echo livekit || echo queue
}

cmd_status() {
  load_layout; secrets_env; mem_split; ALLOW_DIRTY=1 revs
  docker ps -a --filter label=com.docker.compose.project=loadlab-iso \
    --format '{{.Label "com.docker.compose.service"}}\t{{.Image}}\t{{.Status}}' | sort | while IFS=$'\t' read -r svc img st; do
      local c="loadlab-iso-$svc-1" cpus mem
      cpus="$(docker inspect -f '{{.HostConfig.CpusetCpus}}' "$c" 2>/dev/null)"
      mem="$(docker inspect -f '{{.HostConfig.Memory}}' "$c" 2>/dev/null)"
      [[ "$mem" == 0 ]] && mem="-" || mem="$(( mem / 1048576 ))MiB"
      printf '  %-12s %-34s cpus %-10s mem %-8s %s\n' "$svc" "$img" "$cpus" "$mem" "$st"
    done
  printf '  mode: %s, layout: %s\n' "$(mode)" "$(layout)"
  local sl
  for sl in "$SLICE_SINGLE" "$SLICE_MULTI"; do
    [[ -d "/sys/fs/cgroup/$sl" ]] || continue
    local max cur; max="$(cat "/sys/fs/cgroup/$sl/memory.max")"; cur="$(cat "/sys/fs/cgroup/$sl/memory.current")"
    [[ "$max" == max ]] && max="no limit" || max="$(( max / 1048576 )) MiB"
    printf '  slice %-20s memory %5s MiB of %s\n' "$sl" "$(( cur / 1048576 ))" "$max"
  done
  [[ "$(mode)" == backend ]] && printf '  backend VOICE_SIM_RUNTIME: %s (scripts/runtime.sh queue|livekit)\n' "$(backend_runtime)"
  printf '  graphs: http://127.0.0.1:13000 (Systems: CPU and memory)\n'
  [[ -f "$STATE_DIR/recording" ]] && printf '  recording into: %s\n' "$(cut -d' ' -f3 "$STATE_DIR/recording")"
  curl -sf -m 2 http://127.0.0.1:18080/healthz >/dev/null 2>&1 && printf '  single /healthz: %s\n' "$(curl -s http://127.0.0.1:18080/healthz)"
  printf '  checked out: subsystems %s (%s), single %s (%s), loadlab %s\n' \
    "$(git -C "$SUBSYSTEMS_DIR" rev-parse --abbrev-ref HEAD)" "$SUBSYSTEMS_REV" \
    "$(git -C "$SINGLE_DIR" rev-parse --abbrev-ref HEAD)" "$SINGLE_REV" "$LOADLAB_REV"
}

collect_audio() {  # out: move the saved audio of this run's calls into <out>/audio and analyze it
  local out="$1"
  [[ -s "$out/aut-calls.jsonl" ]] || return 0
  mkdir -p "$out/audio"
  python3 -I - "$out/aut-calls.jsonl" "$RUN_DIR/audio" "$out/audio" <<'PY'
import json, shutil, sys
from pathlib import Path
records, src, dst = Path(sys.argv[1]), Path(sys.argv[2]), Path(sys.argv[3])
for line in records.read_text().splitlines():
    sid = json.loads(line)["session_id"]
    for ext in (".pcm", ".arrivals", ".json"):
        f = src / f"{sid}{ext}"
        if f.exists():
            shutil.move(str(f), dst / f.name)
PY
  (cd "$ROOT" && env -u VIRTUAL_ENV uv run -q loadlab audio analyze --dir "$out/audio" >/dev/null) || true
}

write_manifest() {  # out, system, label, args...: what was tested, next to the results
  local out="$1" system="$2" label="$3"; shift 3
  local cpus mem
  [[ "$system" == single ]] && { cpus="$SINGLE_CPUS"; mem="$SINGLE_MEM"; } || { cpus="$MULTI_CPUS"; mem="$MULTI_MEM"; }
  python3 -I - "$out/manifest.json" "$system" "$label" "$(mode)/$(layout)" "$cpus" "$INFRA_CPUS" "$mem" \
    "$NVA_MEM" "$BRIDGE_MEM" "$RECORDER_MEM" "$WARM_CALLS" "$@" <<'PY'
import json, subprocess, sys
out, system, label, mode, sut, infra, total, nva, bridge, rec, warm, *args = sys.argv[1:]
images = {s: subprocess.run(["docker", "inspect", "-f", "{{.Config.Image}}", f"loadlab-iso-{s}-1"],
                            capture_output=True, text=True).stdout.strip() or None
          for s in ["nva", "bridge", "recorder", "single", "mock-aut", "livekit"]}
json.dump({"system": system, "label": label, "mode": mode, "images": images, "sut_cpus": sut, "infra_cpus": infra,
           "sut_mem_total": total, "mem": {"nva": nva, "bridge": bridge, "recorder": rec, "single": total},
           "warm_calls": warm, "args": args}, open(out, "w"), indent=2)
PY
}

cmd_record() {  # start <label> | stop: resources and the mock's records while something else (the UI) starts calls
  local action="${1:-}"
  load_layout; secrets_env; mem_split; ALLOW_DIRTY=1 revs
  case "$action" in
    start)
      local label="${2:-}"; [[ -n "$label" ]] || die "record start <label>"
      [[ -f "$STATE_DIR/recording" ]] && die "already recording into $(cut -d' ' -f3 "$STATE_DIR/recording"): record stop first"
      local system=multi
      [[ "$(docker inspect -f '{{.State.Running}}' loadlab-iso-single-1 2>/dev/null)" == true ]] && system=single
      # Both up (pair): the one the backend sends calls to.
      if [[ "$(layout)" == pair ]]; then [[ "$(backend_runtime)" == livekit ]] && system=multi || system=single; fi
      local out="$RUN_DIR/$label-$(date +%Y%m%d-%H%M%S)"
      mkdir -p "$out"
      write_manifest "$out" "$system" "$label" record
      # Backend mode: also sample the backend's process group (Node plus the ffmpeg runs it starts for audio).
      local hosts=()
      if [[ "$(mode)" == backend ]]; then
        local bpid bpgid
        bpid="$(ss -ltnpH 'sport = :3002' 2>/dev/null | grep -oE 'pid=[0-9]+' | head -1 | cut -d= -f2)"
        bpgid="$(ps -o pgid= -p "${bpid:-0}" 2>/dev/null | tr -d ' ')"
        if [[ -n "$bpgid" ]]; then hosts=(--host "backend=$bpgid"); say "backend" "sampling process group $bpgid"
        else say "backend" "not found on :3002; its CPU is not recorded"; fi
      fi
      (cd "$ROOT" && exec setsid env -u VIRTUAL_ENV taskset -c "$INFRA_CPUS" uv run -q loadlab resources sample \
        --project loadlab-iso --file "$out/resources.jsonl" --interval 2 "${hosts[@]}" </dev/null >/dev/null 2>&1) &
      echo "$! $(wc -l < "$RUN_DIR/aut-calls.jsonl" 2>/dev/null || echo 0) $out" > "$STATE_DIR/recording"
      say "recording" "$system ($(mode) mode) -> $out" ;;
    stop)
      [[ -f "$STATE_DIR/recording" ]] || die "not recording"
      local pid start out; read -r pid start out < "$STATE_DIR/recording"
      kill -- "-$pid" 2>/dev/null || kill "$pid" 2>/dev/null || true
      rm -f "$STATE_DIR/recording"
      tail -n +$(( start + 1 )) "$RUN_DIR/aut-calls.jsonl" > "$out/aut-calls.jsonl" 2>/dev/null || true
      collect_audio "$out"
      (cd "$ROOT" && env -u VIRTUAL_ENV uv run -q loadlab resources summarize --out "$out" >/dev/null) || true
      say "recorded" "$out ($(wc -l < "$out/aut-calls.jsonl") calls seen by the mock)" ;;
    *) die "record start <label> | record stop" ;;
  esac
}

cmd_drive() {
  local system="${1:-}" label="${2:-}"
  [[ "$system" == multi || "$system" == single ]] && [[ -n "$label" ]] || die "drive multi|single <label> [drive options]"
  shift 2
  load_layout; secrets_env; mem_split; ALLOW_DIRTY=1 revs
  [[ "$(mode)" == driver ]] || die "the environment is in backend mode (UI runs): scripts/isolated.sh up $system first"
  local svc; [[ "$system" == multi ]] && svc=nva || svc=single
  [[ "$(docker inspect -f '{{.State.Running}}' "loadlab-iso-$svc-1" 2>/dev/null)" == true ]] \
    || die "$system is not up: scripts/isolated.sh up $system"
  local out="$RUN_DIR/$label-$(date +%Y%m%d-%H%M%S)"
  mkdir -p "$out"
  local aut_start; aut_start="$(wc -l < "$RUN_DIR/aut-calls.jsonl" 2>/dev/null || echo 0)"
  write_manifest "$out" "$system" "$label" "$@"
  local common=(--aut-url "ws://mock-aut:8765/ws?profile=${PROFILE:-realistic}" --provider-url http://fake-openai:8766/v1
                --sink-port "$SINK_PORT" --label "$label" --out "$out")
  # Resources from cgroup v2 for every container, with an idle baseline before the first call.
  (cd "$ROOT" && exec env -u VIRTUAL_ENV taskset -c "$INFRA_CPUS" uv run -q loadlab resources sample \
    --project loadlab-iso --file "$out/resources.jsonl" --interval 2) &
  local sampler=$!
  say "baseline" "${BASELINE_S:-20}s idle before the first call"
  sleep "${BASELINE_S:-20}"
  say "drive" "$system -> $out"
  local rc=0
  if [[ "$system" == multi ]]; then
    (cd "$ROOT" && env -u VIRTUAL_ENV LIVEKIT_URL=http://127.0.0.1:17880 LIVEKIT_API_KEY=loadlab \
      REDIS_URL=redis://127.0.0.1:16379/0 taskset -c "$INFRA_CPUS" uv run loadlab drive --system multi "${common[@]}" "$@") || rc=$?
  else
    (cd "$ROOT" && env -u VIRTUAL_ENV LIVEKIT_API_KEY=loadlab taskset -c "$INFRA_CPUS" uv run loadlab drive \
      --system single --worker-url http://127.0.0.1:18080 "${common[@]}" "$@") || rc=$?
  fi
  sleep 6; kill "$sampler" 2>/dev/null || true; wait "$sampler" 2>/dev/null || true
  (cd "$ROOT" && env -u VIRTUAL_ENV uv run -q loadlab resources summarize --out "$out" >/dev/null) || true
  tail -n +$(( aut_start + 1 )) "$RUN_DIR/aut-calls.jsonl" > "$out/aut-calls.jsonl" 2>/dev/null || true
  collect_audio "$out"
  if [[ "$system" == multi ]]; then
    (cd "$ROOT" && env -u VIRTUAL_ENV S3_ENDPOINT_URL=http://127.0.0.1:19000 AWS_ACCESS_KEY_ID=loadlab \
      AWS_SECRET_ACCESS_KEY="$MINIO_PASSWORD" AWS_DEFAULT_REGION=us-east-1 LIVEKIT_API_KEY=loadlab \
      uv run loadlab verify --out "$out" --aut-records "$out/aut-calls.jsonl" --s3-bucket recordings --audible-sample 5) >/dev/null || true
  else
    (cd "$ROOT" && env -u VIRTUAL_ENV uv run loadlab verify --out "$out" --aut-records "$out/aut-calls.jsonl") >/dev/null || true
  fi
  say "done" "$out (calls.jsonl, summary.json, verify.json, resources.json, audio.json + audio/, aut-calls.jsonl, manifest.json)"
  return "$rc"
}

case "${1:-}" in
  build) cmd_build "${2:-all}" ;;
  up) cmd_up "${2:-}" "${3:-}" ;;
  record) cmd_record "${2:-}" "${3:-}" ;;
  down) cmd_down "${2:-}" ;;
  status) cmd_status ;;
  limits) cmd_limits ;;
  drive) shift; cmd_drive "$@" ;;
  *) sed -n '2,12p' "$0" | sed 's/^# \{0,1\}//'; exit 1 ;;
esac
