# Latency baseline — dev machine (P4.2 / §6.4) · `v9` release model, full stack

**Date:** 2026-12-17 · **Machine:** Apple M5 Pro (macOS, dev machine — *not* a Pi 5)
**Stack:** crispasr **local build `229953ca` (v0.8.60)** server mode (`--transcript-mode clean`) ·
**`v9`** `model-q8_0.gguf` (sha256 `212ed98c6cf7c690…`, 504 MB, `releases/model/`) ·
atcaption-harness @ `78f6ba1` · full production path: energy gate → hotword stack →
post-process plugins → §6.5 normalization
**Corpus:** `releases/atc_lora_dataset_v7/test/` — 266 clips, 1091.5 s audio (same corpus as the
2026-12-13 baseline, for comparability)
**Command:**

```
atcaption-harness ../../releases/atc_lora_dataset_v7/test \
  --pacing 1.0 --latency-out reports/latency-baseline-2026-12-17-v9.jsonl --strict
```

Exit 0 under `--strict`: **32 finals, 0 errors, 0 drops, 1 warning** — the warning is the
degeneration guard truncating one repetition-loop transcript (a v9-specific decode attractor on a
35 s capped utterance; the guard caught it exactly as designed, §6.5). Wall 1091.7 s vs 1091.5 s
audio (+0.02%).

## Results (32 utterances @ 1× pacing)

| leg | min | p50 | p90 | max |
| --- | --: | --: | --: | --: |
| e2e (submit → final) | 84 ms | 372 ms | **463 ms** | 1627 ms |
| inference (/inference wall) | 83 ms | 371 ms | 461 ms | 1626 ms |
| gate (open → close) | 4.9 s | 34.6 s | 34.6 s | 35.0 s |
| queue dwell | 0.06 ms | 0.14 ms | 0.16 ms | 0.21 ms |

Decode ≈ 94× realtime at p50. Residency (§6.1): first-utterance inference 513 ms vs median
371 ms (step-graph cache warm-up). The single 1627 ms max is a cache-bucket compile outlier on
one utterance (kernel-compile lines in the run log at that moment), not a steady-state leg.

## §6.4 verdicts

| §6.4 target | status |
| --- | --- |
| Final ≤ ~4 s after end of a 5 s transmission | **WITHIN on the dev machine** — p90 0.46 s, max 1.63 s (cache outlier); Pi 5 hardware check remains P5.1/P6 |
| Partial cadence, perceived lag < ~2 s | **N/A by architecture** — server mode has no streaming partials (gate-close → final only); a streaming-decode decision would reopen this leg |
| UI event → display < 100 ms | **Not instrumented — open leg, flagged** — the harness scopes the Flutter side out (P3); no UI-side instrumentation exists yet. P4.1 measured the socket leg (AF_UNIX `get_state` round-trip < 10 ms); the render path is unmeasured. Follow-up: instrument event→display in the app during P5/P6 ground tests |

## Comparison vs 2026-12-13 (`v8_all` + crispasr 0.8.58)

| metric | 12-13 (v8_all, 0.8.58) | 12-17 (v9, 229953ca) |
| --- | --: | --: |
| e2e p50 / p90 / max | 305 / 378 / 402 ms | 372 / 463 / 1627 ms |
| inference p50 | 304 ms | 371 ms |
| decode ×RT (p50-ish) | 95–101× | ~94× |
| queue dwell p50 | 0.046 ms | 0.14 ms |
| utterances | 41 | 32 |

The +60–90 ms shift is the v9 model + 0.8.60 binary + the post-processing tier stack combined —
still an order of magnitude inside the 4 s target. Utterance count differs (32 vs 41) because
segmentation is gate-driven and this run used the dev box's ambient settings (squelch 0.00707,
location KE16); the 12-13 run's ambient settings were not recorded. Per-utterance legs are the
comparable numbers.

Per-utterance rows: `latency-baseline-2026-12-17-v9.jsonl` (schema: `id, utc_start, audio_sec,
gate_ms, inference_ms, e2e_ms, queue_ms, open_to_final_ms, decode_x_rt`). Supersedes nothing —
`latency-baseline-2026-12-13.md` remains the `v8_all` record.