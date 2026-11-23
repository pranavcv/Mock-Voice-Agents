#!/usr/bin/env bash
# Long calls on the single service in the pair layout (2 cores, 3 GiB): 20 calls of 10 minutes at once, via MCP.
# Mock agent that never hangs up (turns=0-0), fake LLM profile `loadlab-long` (the persona never ends the call),
# so each call runs to max duration (600 s) or max turns (100). Waits for the capacity campaign to finish first,
# then gives the running fake provider the new profiles/providers.yaml (no rebuild). Log: out/iso/campaign-pair-long.log.
set -uo pipefail
cd "$(dirname "$0")/.."
LOG=out/iso/campaign-pair-long.log
until grep -q "=== .* done" out/iso/campaign-pair-capacity.log 2>/dev/null; do sleep 20; done
# The fake provider reads profiles/providers.yaml at start: copy the new one in and restart only that container,
# so nothing is rebuilt and the system under test is exactly the one the bursts ran on.
echo "=== $(date -u +%FT%TZ) long-call run: fake provider gets the loadlab-long profile" >> "$LOG"
docker cp profiles/providers.yaml loadlab-iso-fake-openai-1:/app/profiles/providers.yaml >> "$LOG" 2>&1
docker restart loadlab-iso-fake-openai-1 >> "$LOG" 2>&1
for _ in $(seq 1 30); do
  [ "$(docker inspect -f '{{.State.Health.Status}}' loadlab-iso-fake-openai-1 2>/dev/null)" = healthy ] && break; sleep 2
done
echo "loadlab-long in the running profile: $(docker exec loadlab-iso-fake-openai-1 grep -c loadlab-long /app/profiles/providers.yaml)" >> "$LOG"
sleep 30
scripts/run_one.sh plong20-single single bfd7da9e-bfdc-488f-9601-e827f4639058 a92b3140-9db5-4641-8d0c-d24a609e80ea \
  "Iso mock agent (long calls, never hangs up)" \
  "pair layout, single service 2 cores / 3 GiB: 20 x 10-minute calls at once via MCP, mock agent + mock providers" 180 >> "$LOG" 2>&1
echo "=== $(date -u +%FT%TZ) done" >> "$LOG"
