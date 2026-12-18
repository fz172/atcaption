# Soak baseline — 2 h sustained daemon session (§10 / task P4.4)

**Date:** 2026-12-17 · **Machine:** Apple M5 Pro (macOS dev box) · **Model:** `v9` q8_0 (`releases/model/`)
**Stack:** crispasr local build `229953ca` (v0.8.60) server mode · full production path
(gate → 4-layer hotwords → post-process plugins → IPC) · harness: `frontend/tools/soak_session.py`
**Workload:** `dev.sh --no-ui --loop --pacing 1.0` — the smoke fixture replayed continuously at
real-time pace (~1,400 server-side decodes over the run) **plus** the 522-aircraft KPAO ADS-B
trace replayed as paced GDL 90 UDP packets (traffic churn) **plus** a contract client on the
daemon socket (the UI's IPC surface) polling `get_state` every 30 s. Sampler every 60 s:
daemon/server RSS, thread count, log size, queue/buffer/gdl90 state. Mid-session resilience
probe at T/2: SIGTERM to the crispasr server child.
**Duration:** 2.02 h (122 samples) — shortened from the planned 4 h at the user's request;
all §10 criteria were already settled by the 2 h mark.

## Results

| signal | value | verdict |
| --- | --- | --- |
| daemon RSS | 20.1–31.4 MB (starts ~31, settles ~20; **no growth**) | no daemon leak |
| crispasr server RSS | 612.5–705.9 MB (warm-up band; flat after) | model residency stable |
| daemon threads | max 5, settles 3 | no thread leak |
| message buffer | pinned at **50 = cap**, never over | bounded deque (§10 buffer) holds |
| queue depth / dropped | 0 / 0 across all samples | no backpressure buildup |
| GDL 90 | available in **122/122** samples; traffic table 0–15 tails | churn + TTL pruning clean |
| daemon log | 7.6 KB → 659.6 KB (~326 KB/h) vs 512 MB cap | rolling cap nowhere near tripped |
| errors / drops | 0 ERROR lines, 0 dropped utterances, 0 guard warnings | no corruption |
| **Resilience probe (T/2)** | SIGTERM @ t=7200.8 s → respawn @ 7201.9 s → `recovered after restart #1` → decodes resume (1356 → 1399) | supervisor self-heals; §10 Reliability |

## §10 criteria disposition

- **Memory:** daemon ~20–31 MB + server ~0.7 GB — inside the §10 envelope with margin; no swap
  pressure observed on the dev box. **UI-side memory not exercised** (soak runs `--no-ui`): the
  UI's 200-message cap, reconnect and render memory are covered by the Dart suite
  (`cockpit_ui_test.dart` eviction/recovery tests) + the P4.1 live connect; an attached-UI soak
  is recommended during P6 ground tests.
- **Reliability:** supervisor restart verified live; UI reconnect + `get_state` buffer restore
  covered by P3.3/P4.1 tests + evidence.
- **Performance:** no strict soak thresholds; e2e latency lives in
  `latency-baseline-2026-12-17-v9.md` (p90 0.46 s).

## Caveats

- Client-side event totals were not captured by this run's harness version (in-memory only at
  exit; the run was ended early at the user's request). The committed `soak_session.py` now
  samples event counters and supports a finalize sentinel file
  (`touch <finalize-file>` ends a run with a full summary), so future soaks are re-shortenable
  losslessly.
- "Multi-hour" = 2.02 h here by user decision; the 4 h plan remains the P6 ground-test default.

Raw samples: `/tmp/soak_samples.jsonl` (per-minute); summary: `/tmp/soak_results_2h.json`.