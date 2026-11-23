#!/usr/bin/env bash
# The three services in the pair layout (2 cores, 3 GiB shared by nva, bridge and recorder): bursts of 5, 8, 12 and
# 16 calls at once, then 5 calls of 10 minutes at once, all via MCP, mock agent + mock providers. Same method as the
# single service's campaign_pair_capacity.sh / campaign_pair_long.sh. Switches the backend to the livekit runtime
# and back to queue at the end. Log: out/iso/campaign-pair-three.log.
set -uo pipefail
cd "$(dirname "$0")/.."
LOG=out/iso/campaign-pair-three.log
AGENT=f1a36f92-c342-4088-a68a-2e85fa583f1e
NAME="Iso mock agent (continuous, firehose)"
declare -A DS=([5]=af36a163-7941-41cc-ad2d-cae71db0247d [8]=b8903a4a-01fe-4fc5-9012-17f98ea7f1ed
               [12]=45ce86f3-6c7c-492a-b74e-704dd06b1994 [16]=f3ff88d1-a80e-4d45-acf5-a0f0d4be3a94)
echo "=== $(date -u +%FT%TZ) pair campaign: three services, 2 cores / 3 GiB" >> "$LOG"
scripts/runtime.sh livekit >> "$LOG" 2>&1
for n in ${STEPS:-5 8 12 16}; do
  echo "--- $(date -u +%T) burst $n" >> "$LOG"
  scripts/run_one.sh "p3cap$n-multi" multi "${DS[$n]}" "$AGENT" "$NAME" \
    "pair layout, three services 2 cores / 3 GiB: $n calls at once via MCP, mock agent + mock providers" 150 >> "$LOG" 2>&1
  sleep 20
done
echo "--- $(date -u +%T) long: 5 x 10-minute calls" >> "$LOG"
scripts/run_one.sh p3long5-multi multi efca2b00-c4ff-47d7-af2d-e354c7f23859 a92b3140-9db5-4641-8d0c-d24a609e80ea \
  "Iso mock agent (long calls, never hangs up)" \
  "pair layout, three services 2 cores / 3 GiB: 5 x 10-minute calls at once via MCP, mock agent + mock providers" 180 >> "$LOG" 2>&1
scripts/runtime.sh queue >> "$LOG" 2>&1
echo "=== $(date -u +%FT%TZ) done" >> "$LOG"
