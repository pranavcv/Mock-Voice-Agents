#!/usr/bin/env bash
# Part 2 of the overnight campaign (2026-11-22): where the single service breaks, then 30-minute soaks at ~70% of each
# system's stutter-free limit from part 1 (three services clean up to 10 -> 7; single clean up to 40 -> 28).
# Closed loop: a finished call is replaced at once, so N stay in flight for the whole hold. Logs to
# out/iso/campaign-night.log, one run folder per test.
set -uo pipefail
cd "$(dirname "$0")/.."
LOG=out/iso/campaign-night.log
export PROFILE="realistic&silence=fill&events=firehose"
say() { echo "$(date -u +%FT%TZ) $*" | tee -a "$LOG"; }
healthy() {
  for _ in $(seq 1 60); do
    local ok=0; for c in "$@"; do docker ps --filter "name=loadlab-iso-$c-1" --format '{{.Status}}' | grep -q healthy && ok=$((ok+1)); done
    [[ $ok == "$#" ]] && return 0; sleep 3
  done; say "WARN: $* not healthy"; }
summary() {
  python3 - "$1" <<'EOF'
import json, sys
d = sys.argv[1]
try: s = json.load(open(f"{d}/summary.json"))
except Exception as e: s = {"err": str(e)}
try: a = json.load(open(f"{d}/audio.json"))
except Exception: a = {}
o = s.get("overall", {}); au = a.get("summary", {})
print({k: o.get(k) for k in ("calls", "healthy", "outcomes", "ended_reasons", "launch_to_first_audio_s")},
      {k: au.get(k) for k in ("calls", "calls_with_dropouts", "per_speech_min", "longest_ms")})
EOF
}
run() { # run <system> <label> <drive args...>
  local sys=$1 l=$2; shift 2
  scripts/isolated.sh drive "$sys" "$l" "$@" > "out/iso/run-$l.log" 2>&1
  say "$l $(summary "$(ls -d out/iso/"$l"-* | tail -1)")"
  sleep 45
}

say "=== part 2 start"
scripts/isolated.sh up single >> "$LOG" 2>&1; healthy single; sleep 20
run single wave80-single --steps 80 --max-calls 80 --hold 900 --launch-rate 20 --max-duration 120 --call-timeout 420
run single soak28-single --steps 28 --hold 1800 --launch-rate 2 --max-duration 120 --call-timeout 420
scripts/isolated.sh up multi >> "$LOG" 2>&1; healthy nva bridge recorder; sleep 20
run multi soak7-multi --steps 7 --hold 1800 --launch-rate 2 --max-duration 120 --call-timeout 420
say "=== part 2 end"
