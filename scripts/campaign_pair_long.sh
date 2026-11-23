#!/usr/bin/env bash
# Long calls on the single service in the pair layout (2 cores, 3 GiB): 20 calls of 10 minutes at once, via MCP.
# Mock agent that never hangs up (turns=0-0), fake LLM profile `loadlab-long` (the persona never ends the call),
# so each call runs to max duration (600 s) or max turns (100). Waits for the capacity campaign to finish first,
# then re-ups the pair layout so the mocks pick up profiles/providers.yaml. Log: out/iso/campaign-pair-long.log.
set -uo pipefail
cd "$(dirname "$0")/.."
LOG=out/iso/campaign-pair-long.log
until grep -q "=== .* done" out/iso/campaign-pair-capacity.log 2>/dev/null; do sleep 20; done
echo "=== $(date -u +%FT%TZ) long-call run: re-up pair layout with the new provider profile" >> "$LOG"
scripts/isolated.sh up pair --backend >> "$LOG" 2>&1 || { echo "up failed" >> "$LOG"; exit 1; }
sleep 30
scripts/run_one.sh plong20-single single bfd7da9e-bfdc-488f-9601-e827f4639058 a92b3140-9db5-4641-8d0c-d24a609e80ea \
  "Iso mock agent (long calls, never hangs up)" \
  "pair layout, single service 2 cores / 3 GiB: 20 x 10-minute calls at once via MCP, mock agent + mock providers" 180 >> "$LOG" 2>&1
echo "=== $(date -u +%FT%TZ) done" >> "$LOG"
