#!/usr/bin/env bash
# One backend-mode run, recorded and collected end to end:
#   scripts/run_one.sh <label> single|multi <dataset-id> <agent-id> "<agent name>" "<note>" [drain-seconds]
# Assumes `scripts/backend.sh <system>` and `scripts/isolated.sh up <system> --backend` are already done.
# Samples 30 s of idle before the trigger (used as the CPU baseline), waits for every item, drains (default 150 s,
# the backend's post-call audio work), stops recording, and runs collect_run.py with --window and --idle.
set -euo pipefail
cd "$(dirname "$0")/.."
label=$1 system=$2 dataset=$3 agent=$4 agent_name=$5 note=$6 drain=${7:-150}

scripts/isolated.sh record start "$label" 2>&1 | tail -1
I0=$(date -u +%T); sleep 30; I1=$(date -u +%T)
T0=$(date -u +%T)
R=$(uv run python scripts/mcp_local.py netra_trigger_voice_simulation \
  "{\"name\":\"$label\",\"datasetId\":\"$dataset\",\"agentId\":\"$agent\"}" |
  python3 -c "import json,sys;print(json.load(sys.stdin)['testRunId'])")
echo "test run $R triggered at $T0"
scripts/wait_run.sh "$R"
sleep "$drain"
T1=$(date -u +%T)
scripts/isolated.sh record stop 2>&1 | tail -1
D=$(ls -d out/iso/"$label"-* | tail -1)
uv run python scripts/collect_run.py "$D" --label "$label" --system "$system" --agent "$agent_name" \
  --test-run "$R" --window "$T0" "$T1" --idle "$I0" "$I1" --date "$(date -u +%F)" --note "$note" |
  python3 -c "import json,sys;e=json.load(sys.stdin);print(e['outcome'],e['durations_ms'],{k:v for k,v in e['cpu_s_above_idle'].items() if k in ('single','nva','bridge','recorder','livekit','backend')})"
echo "collected into $D"
