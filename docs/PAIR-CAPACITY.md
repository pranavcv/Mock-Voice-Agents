# Single service vs three services at 2 cores and 3 GiB: capacity and long calls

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

---

## The three services, same setup (added 2026-11-23, 17:30–18:06 UTC)

The three services (netra-voice-subsystems `develop`, images `7faf2ac267`):
- **resources:** nva, bridge and recorder on cores 2-3 (4 threads), sharing one 3 GiB limit on their slice;
- **backend:** the same branch with `VOICE_SIM_RUNTIME=livekit`, same mock agent and providers, all calls at once
  through MCP;
- **steps:** smaller, because the 5-call burst earlier today already reached 76% CPU.

Runs: `out/iso/p3cap{5,8,12,16}-multi-*`, `out/iso/p3long5-multi-*`; log `out/iso/campaign-pair-three.log`.

### Bursts (2-minute calls)

| Calls at once | 5 | 8 | 12 | 16 |
|---|---|---|---|---|
| Completed | **2/5** | 8/8 | **7/12** | **5/16** |
| Failed: "bridge never joined" (LiveKit refused the dispatch) | 3 | 0 | 0 | 0 |
| Failed: "user left, no end-of-call report" (nva killed) | 0 | 0 | 5 | 11 |
| Processes killed for memory | 0 | 0 | 5 | 11 |
| Peak CPU, % of 2 cores (average) | 25% (12%) | 86% (47%) | **100%** (49%) | **100%** (49%) |
| Peak CPU pressure | 13% | 73% | 100% | 100% |
| Peak memory, of 3072 MiB (nva / bridge / recorder) | 2142 (1200 / 394 / 541) | 2905 (1531 / 624 / 750) | **3072** (1637 / 789 / 924) | **3072** (1676 / 941 / 927) |
| Calls with audio holes / longest | 1 of 2 / **7.8 s** | 0 of 8 | 3 of 12 / 76 ms | 3 of 16 / 519 ms |
| Worker CPU per call-minute (services + LiveKit) | 9.2 | 21.9 | 26.1 | 31.3 |

LiveKit logged 12 "no workers with sufficient capacity" refusals (10 bridge, 2 recorder), all during the 5-call
burst and the start of the long-call run. This is the known three-service dispatch bug: while the agent servers
spawn job processes they report themselves over `load_threshold`, LiveKit refuses the job, and nothing retries.
It hit at 5 calls and not at 8, as before: it depends on timing, not load.

### Long calls: 5 calls of 10 minutes at once

| | |
|---|---|
| Completed | **3/5**: 2 failed "bridge never joined" (dispatch refused); of the 3, two ran the full 10 minutes (93 and 100 turns) and one ended after 150 s |
| CPU | average 18%, peak 38% of 2 cores |
| Memory | peak 2173 MiB (1.36 GiB at idle) |
| Worker CPU per call-minute | 21.5 |
| Audio | clean on the 3 that ran |

## Side by side (2 cores, 3 GiB each)

| | Single service | Three services |
|---|---|---|
| Idle memory | 0.35 GiB | 1.36–1.64 GiB |
| Memory per extra call | ~72 MiB | ~140–190 MiB (nva ~60, recorder ~45, bridge ~35) |
| Clean limit | ~20–25 calls | ~5–8 calls |
| First failures | 40 calls (memory; all re-run and completed) | 5 calls (dispatch refused, not retried) |
| Breaks | 50 calls: 13 of 50 failed | 12 calls: 5 of 12; 16 calls: 11 of 16 |
| Worker CPU per call-minute | 4.5–8.4 | 9–31 |
| 10-minute calls | 20 at once, 20/20 completed, 32% CPU | 5 at once, 3/5 completed, 18% CPU |
| When calls fail | killed calls are re-run by the queue; only repeat deaths fail | refused or killed calls fail; nothing retries |

**At the same 2 cores and 3 GiB:**
- **Capacity:** the single service carries about 4 times the calls before the audio degrades (20–25 against 5–8),
  and about 4 times before calls start failing (40 against 12, or 5 when the dispatch bug hits).
- **Memory:** the three services spend almost half their memory before any call starts.
- **Failures:** their failures are permanent, because no retry exists on their path. The single service turned its
  first 6 memory kills into completed calls through the queue.
