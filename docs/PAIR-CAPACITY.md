# Single service at 2 cores and 3 GiB: capacity and long calls

2026-11-23. The single service (netra-voice-agent `feat/queue-runtime`, image `3a36dfc5c4`) in the pair layout:
- **resources:** cores 0-1 (4 threads) and a 3 GiB memory limit on its whole cgroup slice;
- **backend:** combat-ai-core `feat/voice-sim-queue` with `VOICE_SIM_RUNTIME=queue`;
- **agent and providers:** the mock agent and mock providers;
- **trigger:** every run started through MCP (`netra_trigger_voice_simulation`), all of a dataset's calls at once.

CPU and memory come from the system's slice (`loadlab cgroups` into Prometheus; the Grafana "Systems: CPU and
memory" dashboard shows the same). Audio quality is what the mock agent actually received from the persona.
Runs: `out/iso/pcap{20,30,40,50}-single-*`, `out/iso/plong20-single-*`; logs `out/iso/campaign-pair-*.log`.

## Results

### Bursts: N calls at once (2-minute calls)

| Calls at once | 20 | 30 | 40 | 50 |
|---|---|---|---|---|
| Completed | 20/20 | 30/30 | 40/40 | **37/50** (13 failed) |
| Call processes killed for memory | 0 | 0 | 6 (re-run by the queue, all completed) | **63** (50 re-run; 13 died again and were reported failed) |
| Peak CPU, % of 2 cores (average) | 36% (27%) | 81% (50%) | **99%** (56%) | **99%** (65%) |
| Peak CPU pressure | 12% | 62% | 100% | 100% |
| Peak memory, of 3072 MiB | 1780 | 2528 | **3072 (at the limit)** | **3072** |
| Calls with audio holes (calls the mock saw) | 1 of 21 | 4 of 30 | 23 of 46 | 49 of 100 |
| Holes per minute of persona speech | 0.26 | 0.99 | 3.2 | 4.8 |
| Longest hole | 0.6 ms | 277 ms | 794 ms | **9.6 s** |
| Worker CPU per call-minute | 4.5 CPU-s | 5.8 | 7.2 | 8.4 |
| Backend CPU (post-call audio etc.) | 249 CPU-s | 446 | 689 | 498 |
| Traces / recordings processed | 20 / 20 | 30 / 30 | 40 / 40 | 37 / 37 |

The mock saw more calls than were triggered at 40 and 50 because killed calls were run again.

### Long calls: 20 calls of 10 minutes at once

| | |
|---|---|
| Completed | 20/20, each ran its full 600 s (73–100 turns, average 89) |
| CPU | average 32%, peak 40% of 2 cores; pressure peak 10% |
| Worker CPU per call-minute | 4.0 CPU-s |
| Audio | 8 holes in 44 minutes of persona speech (0.18 per minute), longest 451 ms |
| Memory | 1.75 GiB a minute in, rising steadily to 2.49 GiB before the calls ended; back to 0.35 GiB after |
| Recordings | 20/20 WAVs written during the calls (about 38 MB each, multipart); the backend's processing was still working through them when this was written (12/20 done, none failed) |
| Traces | 20/20 |

## What it means

1. **The clean limit at 2 cores and 3 GiB is about 20–25 calls at once.**
   - At 20: 36% CPU peak and no audible holes.
   - At 30: CPU peaks at 81%, and 4 calls had short holes (up to 0.28 s). Usable, but past "clean".
2. **Memory is what breaks it, not CPU.**
   - Each 2-minute call costs about 72 MiB on top of a 0.35 GiB base, so 3 GiB holds about 37 calls. At 40
     calls the slice reached its limit and the kernel killed call processes.
   - The queue design worked as intended at 40: the 6 killed calls went back on the queue and all completed. At
     50, 13 calls were killed on both attempts and reported failed ("worker process stopped unexpectedly").
   - A smaller pod should therefore cap `WORKER_CONCURRENCY` by memory as well as CPU: about 30 for 3 GiB with
     headroom, or give it more memory.
3. **CPU per call rises with load** (4.5 → 8.4 CPU-s per call-minute) as the event loops contend. The pressure
   reading says the same: 12% at 20, 62% at 30, 100% at 40.
4. **Long calls use more memory the longer they run: about 4.5 MiB per call per minute.** It is the calls' own
   memory (anonymous, not cache), and it is all freed when the calls end.
   - Over 10 minutes, 20 calls grew by about 740 MiB.
   - Projected to 60-minute calls, that is about 270 MiB more per call. At 3 GiB, about 10 such calls at once
     would fit.
   - Likely sources:
     - the conversation history the persona's LLM context keeps;
     - the transcript and event logs (the event log holds up to 5000 events);
     - the S3 recorder holding part 1 of the WAV (5 MiB) until the call ends, plus up to 5 MiB pending.
   - Worth measuring per source before long calls are common.
5. **Long calls are otherwise stable.** 10-minute calls ran at a lower CPU cost per minute than short bursts
   (4.0), with near-clean audio and every call completing its full duration.
6. **The backend's post-call audio work is the slow part for long calls.** Twenty 10-minute recordings queue
   behind its recording worker (3 at a time). Fine for results, but it delays evaluation.

## Listening to the calls

Every completed call has a trace and its recording in the UI under the test runs named `pcap20-single` …
`pcap50-single` and `plong20-single`. The calls with holes are in the bursts of 30 and more; the 50-call run's
failed items show the reason in the UI. The mock agent's lines are pre-recorded and the persona runs on the mock
models, so the conversations themselves are not meaningful.

## Setup used

| | |
|---|---|
| Datasets | "loadlab mock 20" `6edb3dc9`, "loadlab mock 30/40/50" `1224693a` / `a1e53e81` / `482d288b` (created through MCP, the same 20 scenarios cycled), "loadlab long 20 (10-minute calls)" `bfd7da9e` |
| Agents | "Iso mock agent (continuous, firehose)" `f1a36f92`; "Iso mock agent (long calls, never hangs up)" `a92b3140` (`turns=0-0`) |
| Providers | mock (`mock-models`); long calls use LLM model `loadlab-long` (profile `long-calls`: the persona never ends the call) |
| Limits | 2-minute calls, 20 turns (bursts); 10-minute calls, 100 turns (long) |
| Scripts | `scripts/campaign_pair_capacity.sh`, `scripts/campaign_pair_long.sh` |
