#!/usr/bin/env bash
# wait_run.sh <run_id>: wait until every item of the run is completed/failed, then summarise.
R=$1
for i in $(seq 1 120); do
  s=$(docker exec combat-ai-core-postgres-1 psql -U postgres -d tenant1 -Atc "select count(*) filter (where run_status in ('completed','failed'))||'/'||count(*) from test_run_items where run_id='$R'")
  d=${s%/*}; t=${s#*/}
  if [[ "$t" -gt 0 && "$d" == "$t" ]]; then echo "done $s at $(date -u +%T)"; break; fi
  sleep 5
done
docker exec combat-ai-core-postgres-1 psql -U postgres -d tenant1 -c "select left(id::text,8) item, run_status st, metadata->>'voice_integration_type' integ, metadata->>'voice_ended_by' by, metadata->>'voice_turns' turns, metadata->>'voice_duration_ms' dur_ms, metadata->'voice_audio_delivery'->>'chunksDropped' dropped, left(metadata->>'failure_reason',90) fail, updated_at::time(0) ended from test_run_items where run_id='$R' order by created_at"
