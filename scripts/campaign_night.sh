#!/usr/bin/env bash
# Overnight campaign, 2026-11-22, parity builds (single 8606b2b, three services 6187bf7), realistic mock
# (continuous audio + firehose events). Every step logs to out/iso/campaign-night.log and its own run folder.
#   A. Backend mode (product path, includes the backend's post-call work): bursts of N items at once.
#      three services: 20;  single: 4, 5, 10, 20.
#   B. Driver mode (stutter check): one wave of N calls at once, 120 s cap, audio analyzed per call.
#      three services: 4, 6, 8, 10, 12, 14, 16;  single: 10, 20, 30, 40, 50, 60.
set -uo pipefail
cd "$(dirname "$0")/.."
LOG=out/iso/campaign-night.log
A=f1a36f92-c342-4088-a68a-2e85fa583f1e
N="Iso mock agent (continuous, firehose)"
declare -A DS=([4]=83d0cba0-78e6-4d53-930d-a2eb6c458d52 [5]=af36a163-7941-41cc-ad2d-cae71db0247d
               [10]=b1f4047f-26c5-4b07-818e-b0698abbc318 [20]=6edb3dc9-c525-4911-91a8-3dbcd87a541e)
say() { echo "$(date -u +%FT%TZ) $*" | tee -a "$LOG"; }
healthy() { # wait until the given containers report healthy
  for _ in $(seq 1 60); do
    local ok=0; for c in "$@"; do docker ps --filter "name=loadlab-iso-$c-1" --format '{{.Status}}' | grep -q healthy && ok=$((ok+1)); done
    [[ $ok == "$#" ]] && return 0; sleep 3
  done; say "WARN: $* not healthy"; }
burst() { # burst <system> <n>
  local sys=$1 n=$2 l="nburst$2-$1" S D
  S=$(date -u +%FT%TZ)
  scripts/run_one.sh "$l" "$sys" "${DS[$n]}" "$A" "$N" "burst of $n via backend, realistic mock, $sys parity build" 240 \
    > "out/iso/run-$l.log" 2>&1
  D=$(ls -d out/iso/"$l"-* | tail -1)
  docker logs --since "$S" loadlab-iso-livekit-1 > "$D/livekit.log" 2>&1
  say "$l refusals=$(grep agenthandler.go "$D/livekit.log" | grep -c 'sufficient capacity') $(tail -2 "out/iso/run-$l.log" | head -1)"
  sleep 60
}
wave() { # wave <system> <n>
  local sys=$1 n=$2 l="wave$2-$1"
  PROFILE="realistic&silence=fill&events=firehose" scripts/isolated.sh drive "$sys" "$l" --steps "$n" --max-calls "$n" \
    --hold 900 --launch-rate 20 --max-duration 120 --call-timeout 420 > "out/iso/run-$l.log" 2>&1
  local D; D=$(ls -d out/iso/"$l"-* | tail -1)
  say "$l $(python3 - "$D" <<'EOF'
import json, sys
d = sys.argv[1]
try: s = json.load(open(f"{d}/summary.json"))
except Exception as e: s = {"err": str(e)}
try: a = json.load(open(f"{d}/audio.json"))
except Exception: a = {}
o = s.get("overall", {})
au = a.get("summary", {})
print({k: o.get(k) for k in ("calls", "healthy", "outcomes", "ended_reasons", "launch_to_first_audio_s")},
      {k: au.get(k) for k in ("calls", "calls_with_dropouts", "per_speech_min", "longest_ms")})
EOF
)"
  sleep 45
}

say "=== campaign start"
say "--- A. backend mode, three services"
burst multi 20
say "--- A. backend mode, single"
scripts/backend.sh single >> "$LOG" 2>&1
scripts/isolated.sh up single --backend >> "$LOG" 2>&1; healthy single; sleep 20
for n in 4 5 10 20; do burst single "$n"; done
say "--- B. driver mode, three services"
scripts/isolated.sh up multi >> "$LOG" 2>&1; healthy nva bridge recorder; sleep 20
for n in 4 6 8 10 12 14 16; do wave multi "$n"; done
say "--- B. driver mode, single"
scripts/isolated.sh up single >> "$LOG" 2>&1; healthy single; sleep 20
for n in 10 20 30 40 50 60; do wave single "$n"; done
say "=== campaign end"
