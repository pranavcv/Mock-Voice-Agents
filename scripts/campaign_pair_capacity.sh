#!/usr/bin/env bash
# Capacity of the single service in the pair layout (2 cores, 3 GiB): all calls of a dataset at once, through MCP,
# at 20, 30, 40 and 50 calls (mock agent, mock providers, 2-minute calls). Needs `scripts/runtime.sh queue` and
# `scripts/isolated.sh up pair --backend`. Log: out/iso/campaign-pair-capacity.log.
set -uo pipefail
cd "$(dirname "$0")/.."
LOG=out/iso/campaign-pair-capacity.log
AGENT=f1a36f92-c342-4088-a68a-2e85fa583f1e
NAME="Iso mock agent (continuous, firehose)"
declare -A DS=([20]=6edb3dc9-c525-4911-91a8-3dbcd87a541e [30]=1224693a-b23e-4e20-925f-55997f2942a6
               [40]=a1e53e81-0016-4c01-9cfe-cabf4eeee919 [50]=482d288b-7e71-4fbd-aa00-256dfadfc4fb)
echo "=== $(date -u +%FT%TZ) pair capacity campaign: single service, 2 cores / 3 GiB" >> "$LOG"
for n in ${STEPS:-20 30 40 50}; do
  echo "--- $(date -u +%T) burst $n" >> "$LOG"
  scripts/run_one.sh "pcap$n-single" single "${DS[$n]}" "$AGENT" "$NAME" \
    "pair layout, single service 2 cores / 3 GiB: $n calls at once via MCP, mock agent + mock providers" 150 >> "$LOG" 2>&1
  sleep 20
done
echo "=== $(date -u +%FT%TZ) done" >> "$LOG"
