#!/usr/bin/env bash
# The isolated test environment (deploy/isolated/compose.yml): the same CPUs and memory for both systems, one at a time.
#
#   scripts/isolated.sh build [multi|single|mocks|all]   build images from the checked-out commits (refuses dirty trees)
#   scripts/isolated.sh up multi|single                  start the infra and that system (stops the other one)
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
# Images are tagged with each repo's commit, and `drive` writes the tags, CPU sets and limits into the run's
# manifest.json, so every result says exactly what was tested. Secrets are generated once into .isolated/env.
# Outputs: out/iso/<label>-<timestamp>/ (git-ignored). Prometheus http://127.0.0.1:19090, Grafana :13000 (admin,
# GRAFANA_PASSWORD in .isolated/env).
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
COMPOSE_FILE="$ROOT/deploy/isolated/compose.yml"
STATE_DIR="$ROOT/.isolated"
export SUBSYSTEMS_DIR="${SUBSYSTEMS_DIR:-$(cd "$ROOT/../netra-voice-subsystems" && pwd)}"
export SINGLE_DIR="${SINGLE_DIR:-$(cd "$ROOT/../netra-voice-agent" && pwd)}"
export CORPUS_DIR="${CORPUS_DIR:-$ROOT/corpus-data}"
export RUN_DIR="$ROOT/out/iso"
export SUT_CPUS="${SUT_CPUS:-0-2,6-8}"
export INFRA_CPUS="${INFRA_CPUS:-3-5,9-11}"
export SUT_MEM_TOTAL="${SUT_MEM_TOTAL:-6g}"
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
}

mem_split() {  # SUT_MEM_TOTAL (e.g. 6g, 6144m) -> NVA_MEM / BRIDGE_MEM / RECORDER_MEM in MiB, 50/25/25
  local total="$SUT_MEM_TOTAL" mib
  case "$total" in
    *g|*G) mib=$(( ${total%[gG]} * 1024 )) ;;
    *m|*M) mib=${total%[mM]} ;;
    *) die "SUT_MEM_TOTAL must end in g or m: $total" ;;
  esac
  export NVA_MEM="$(( mib / 2 ))m" BRIDGE_MEM="$(( mib / 4 ))m" RECORDER_MEM="$(( mib - mib / 2 - mib / 4 ))m"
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

dc() { docker compose -f "$COMPOSE_FILE" "$@"; }

# --- commands ---------------------------------------------------------------------------------------------------

cmd_build() {
  local what="${1:-all}"
  secrets_env; mem_split; revs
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
  local system="${1:-}"
  [[ "$system" == multi || "$system" == single ]] || die "up multi | up single"
  secrets_env; mem_split; revs
  [[ -f "$CORPUS_DIR/manifest.json" ]] || die "no corpus at $CORPUS_DIR"
  mkdir -p "$RUN_DIR"
  local local_status; local_status="$("$ROOT/scripts/local-stack.sh" status 2>/dev/null || true)"
  if grep -qE '^  (nva|bridge|recorder|aut|providers|livekit) +running' <<<"$local_status"; then
    say "local stack" "stopping it: it would compete for CPU"
    "$ROOT/scripts/local-stack.sh" down --all >/dev/null
  fi
  ensure_images "$system"
  if [[ "$system" == multi ]]; then dc --profile single stop "${SINGLE[@]}" 2>/dev/null || true
  else dc --profile multi stop "${MULTI[@]}" 2>/dev/null || true; fi
  say "infra" "livekit, redis, minio, mocks, monitoring on CPUs $INFRA_CPUS"
  dc up -d --no-build --remove-orphans livekit redis minio mock-aut fake-openai prometheus grafana
  wait_for "minio" 60 curl -sf http://127.0.0.1:19000/minio/health/live
  ensure_bucket
  if [[ "$system" == multi ]]; then
    say "sut" "three services @ $SUBSYSTEMS_REV on CPUs $SUT_CPUS (nva $NVA_MEM, bridge $BRIDGE_MEM, recorder $RECORDER_MEM)"
    dc --profile multi up -d --no-build --force-recreate "${MULTI[@]}"
    for s in "${MULTI[@]}"; do wait_for "$s" 90 registered "$s"; done
  else
    say "sut" "single service @ $SINGLE_REV on CPUs $SUT_CPUS ($SUT_MEM_TOTAL)"
    dc --profile single up -d --no-build --force-recreate single
    wait_for "single service" 120 curl -sf http://127.0.0.1:18080/healthz
  fi
  cmd_status
}

cmd_down() {
  secrets_env; mem_split; revs
  dc --profile multi --profile single stop "${MULTI[@]}" "${SINGLE[@]}" 2>/dev/null || true
  [[ "${1:-}" == "--all" ]] && dc --profile multi --profile single down
  say "down" "${1:-system under test only}"
}

cmd_status() {
  secrets_env; mem_split; ALLOW_DIRTY=1 revs
  docker ps -a --filter label=com.docker.compose.project=loadlab-iso \
    --format '{{.Label "com.docker.compose.service"}}\t{{.Image}}\t{{.Status}}' | sort | while IFS=$'\t' read -r svc img st; do
      local c="loadlab-iso-$svc-1" cpus mem
      cpus="$(docker inspect -f '{{.HostConfig.CpusetCpus}}' "$c" 2>/dev/null)"
      mem="$(docker inspect -f '{{.HostConfig.Memory}}' "$c" 2>/dev/null)"
      [[ "$mem" == 0 ]] && mem="-" || mem="$(( mem / 1048576 ))MiB"
      printf '  %-12s %-34s cpus %-10s mem %-8s %s\n' "$svc" "$img" "$cpus" "$mem" "$st"
    done
  curl -sf -m 2 http://127.0.0.1:18080/healthz >/dev/null 2>&1 && printf '  single /healthz: %s\n' "$(curl -s http://127.0.0.1:18080/healthz)"
  printf '  checked out: subsystems %s (%s), single %s (%s), loadlab %s\n' \
    "$(git -C "$SUBSYSTEMS_DIR" rev-parse --abbrev-ref HEAD)" "$SUBSYSTEMS_REV" \
    "$(git -C "$SINGLE_DIR" rev-parse --abbrev-ref HEAD)" "$SINGLE_REV" "$LOADLAB_REV"
}

running_image() { docker inspect -f '{{.Config.Image}}' "loadlab-iso-$1-1" 2>/dev/null; }

cmd_drive() {
  local system="${1:-}" label="${2:-}"
  [[ "$system" == multi || "$system" == single ]] && [[ -n "$label" ]] || die "drive multi|single <label> [drive options]"
  shift 2
  secrets_env; mem_split; ALLOW_DIRTY=1 revs
  local svc; [[ "$system" == multi ]] && svc=nva || svc=single
  [[ "$(docker inspect -f '{{.State.Running}}' "loadlab-iso-$svc-1" 2>/dev/null)" == true ]] \
    || die "$system is not up: scripts/isolated.sh up $system"
  local out="$RUN_DIR/$label-$(date +%Y%m%d-%H%M%S)"
  mkdir -p "$out"
  local aut_start; aut_start="$(wc -l < "$RUN_DIR/aut-calls.jsonl" 2>/dev/null || echo 0)"
  python3 -I - "$out/manifest.json" <<EOF
import json, subprocess, sys
images = {s: subprocess.run(["docker", "inspect", "-f", "{{.Config.Image}}", f"loadlab-iso-{s}-1"],
                            capture_output=True, text=True).stdout.strip() or None
          for s in ["nva", "bridge", "recorder", "single", "mock-aut", "livekit"]}
json.dump({"system": "$system", "label": "$label", "images": images, "sut_cpus": "$SUT_CPUS",
           "infra_cpus": "$INFRA_CPUS", "sut_mem_total": "$SUT_MEM_TOTAL",
           "mem": {"nva": "$NVA_MEM", "bridge": "$BRIDGE_MEM", "recorder": "$RECORDER_MEM", "single": "$SUT_MEM_TOTAL"},
           "warm_calls": "$WARM_CALLS", "args": sys.argv[2:]}, open(sys.argv[1], "w"), indent=2)
EOF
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
  if [[ "$system" == multi ]]; then
    (cd "$ROOT" && env -u VIRTUAL_ENV S3_ENDPOINT_URL=http://127.0.0.1:19000 AWS_ACCESS_KEY_ID=loadlab \
      AWS_SECRET_ACCESS_KEY="$MINIO_PASSWORD" AWS_DEFAULT_REGION=us-east-1 LIVEKIT_API_KEY=loadlab \
      uv run loadlab verify --out "$out" --aut-records "$out/aut-calls.jsonl" --s3-bucket recordings --audible-sample 5) >/dev/null || true
  else
    (cd "$ROOT" && env -u VIRTUAL_ENV uv run loadlab verify --out "$out" --aut-records "$out/aut-calls.jsonl") >/dev/null || true
  fi
  say "done" "$out (calls.jsonl, summary.json, verify.json, resources.json, aut-calls.jsonl, manifest.json)"
  return "$rc"
}

case "${1:-}" in
  build) cmd_build "${2:-all}" ;;
  up) cmd_up "${2:-}" ;;
  down) cmd_down "${2:-}" ;;
  status) cmd_status ;;
  drive) shift; cmd_drive "$@" ;;
  *) sed -n '2,8p' "$0" | sed 's/^# \{0,1\}//'; exit 1 ;;
esac
