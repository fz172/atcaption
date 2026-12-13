# Latency baseline — dev machine (P2.2, §6.4/§11.2) · post gate-cap

**Date:** 2026-12-13 · **Machine:** Apple M5 Pro (macOS, dev machine — *not* a Pi 5)
**Stack:** crispasr 0.8.58 server mode (`--transcript-mode clean`) · `model-q8_0.gguf`
(sha256 `8c97dbabdcff2817…`, 504 MB) · atcaption-harness 0.1.0 @ `1be80ec`
**Corpus:** `releases/atc_lora_dataset_v7/test/` — 266 clips, 1091.5 s audio
**Command:**

```
atcaption-harness ../../releases/atc_lora_dataset_v7/test \
  --pacing 1.0 --latency-out latency-baseline-2026-12-13.jsonl --strict
```

Exit 0 under `--strict`: 41 finals, 0 errors, 0 drops, 0 warnings. Wall 1091.7 s
vs 1091.5 s audio (+0.02%).

**Supersedes** `latency-baseline-2026-12-12.md`, which predates the 35 s gate
cap (`d7b183a`): that run's merged sessions reached 515.7 s per utterance. With
the cap active, directory mode still merges across clips (continuous "flight
session") but every utterance is force-split at 35 s — 41 utterances, 15 of
them exactly at the cap. `gate_ms` therefore measures utterance length
(p50 ≈ 34.5 s); the §6.4-relevant metric remains **e2e = gate-close → final**.

## Results (41 utterances)

| # | audio s | inference ms | e2e ms | queue ms | decode ×RT |
|--:|--------:|-------------:|-------:|---------:|-----------:|
| 1 | 35.0 | 347 | 351 | 0.09 | 101 |
| 2 | 35.0 | 367 | 370 | 0.07 | 95 |
| 3 | 35.0 | 360 | 361 | 0.06 | 97 |
| 4 | 35.0 | 309 | 309 | 0.07 | 114 |
| 5 | 35.0 | 359 | 360 | 0.06 | 98 |
| 6 | 35.0 | 401 | 402 | 0.06 | 87 |
| 7 | 35.0 | 310 | 310 | 0.06 | 113 |
| 8 | 35.0 | 292 | 295 | 0.04 | 120 |
| 9 | 35.0 | 340 | 340 | 0.05 | 103 |
| 10 | 35.0 | 304 | 305 | 0.05 | 115 |
| 11 | 35.0 | 353 | 354 | 0.05 | 99 |
| 12 | 35.0 | 303 | 304 | 0.04 | 116 |
| 13 | 35.0 | 316 | 316 | 0.05 | 111 |
| 14 | 35.0 | 345 | 345 | 0.05 | 102 |
| 15 | 35.0 | 339 | 342 | 0.03 | 103 |
| 16 | 25.7 | 194 | 195 | 0.04 | 132 |
| 17 | 14.0 | 113 | 114 | 0.04 | 123 |
| 18 | 3.5 | 64 | 64 | 0.04 | 55 |
| 19 | 35.0 | 399 | 402 | 0.08 | 88 |
| 20 | 35.0 | 391 | 392 | 0.04 | 90 |
| 21 | 35.0 | 376 | 379 | 0.05 | 93 |
| 22 | 35.0 | 343 | 343 | 0.05 | 102 |
| 23 | 35.0 | 354 | 354 | 0.04 | 99 |
| 24 | 27.4 | 198 | 198 | 0.04 | 139 |
| 25 | 16.1 | 128 | 129 | 0.04 | 125 |
| 26 | 27.2 | 197 | 198 | 0.05 | 138 |
| 27 | 13.9 | 111 | 111 | 0.04 | 126 |
| 28 | 12.1 | 120 | 120 | 0.06 | 101 |
| 29 | 15.6 | 133 | 133 | 0.06 | 118 |
| 30 | 5.5 | 73 | 73 | 0.05 | 75 |
| 31 | 7.4 | 74 | 74 | 0.03 | 100 |
| 32 | 4.0 | 62 | 62 | 0.06 | 65 |
| 33 | 19.1 | 153 | 153 | 0.04 | 125 |
| 34 | 35.0 | 305 | 306 | 0.04 | 115 |
| 35 | 33.2 | 218 | 219 | 0.04 | 152 |
| 36 | 8.3 | 93 | 95 | 0.04 | 90 |
| 37 | 35.0 | 378 | 378 | 0.04 | 93 |
| 38 | 24.7 | 197 | 197 | 0.04 | 126 |
| 39 | 35.0 | 362 | 363 | 0.04 | 97 |
| 40 | 20.8 | 151 | 152 | 0.04 | 138 |
| 41 | 4.0 | 67 | 67 | 0.09 | 60 |

**Percentiles** (raw rows: `latency-baseline-2026-12-13.jsonl`):

| metric | min | p50 | p90 | max |
|---|---:|---:|---:|---:|
| e2e (submit→final) | 62 ms | 305 ms | 378 ms | 402 ms |
| inference (/inference wall) | 62 ms | 304 ms | 376 ms | 401 ms |
| queue dwell | — | 0 ms | — | 0.09 ms |
| decode rate | 54× | 102× | 132× | 152× realtime |

Short utterances (≤ 10 s audio — closest to §6.4's "5 s transmission"):
**e2e 62–95 ms**. At 1× pacing the worker never falls behind (queue dwell
≤ 0.09 ms); e2e ≈ inference + ~4 ms of pipeline overhead.

## §6.4 target comparison

| §6.4 metric | Target | Dev baseline | Verdict |
|---|---|---|---|
| Final after end of transmission | ≤ ~4 s (Pi 5 CPU, projected — hardware-unverified) | p90 **0.38 s**, max 0.40 s; short clips 62–95 ms | **within target** on dev machine |
| Partial update cadence | perceived lag < ~2 s | **N/A** — CrispASR server mode decodes whole gated clips; no streaming partials in the current architecture | not measurable (design decision pending, §6) |
| UI event → display | < 100 ms | out of scope (Flutter side, P3) | pending P3 |

## Comparison with the 2026-12-12 baseline (pre gate-cap)

| | Dec 12 (19 merged) | Dec 13 (41 capped) |
|---|---|---|
| max utterance | 515.7 s | 35.0 s (cap) |
| e2e p50 / p90 / max | 141 / 999 / 2201 ms | 305 / 378 / 402 ms |
| decode p50 | 111× | 102× |

- **p50 rose** (141 → 305 ms) because utterances are now consistently ~35 s of
  audio — more audio per request than the old median (~15 s merged). Inference
  scales ~8.7 ms per audio second, so this is expected, not a regression.
- **p90 fell 2.6× and max fell 5.5×** (999 → 378, 2201 → 402 ms): the
  pathological 515 s merge is gone. The cap buys a *bounded* per-request
  workload — worst-case latency is now ~0.4 s on dev, which is the property
  the §6.4 projection needs on the Pi.

## Observations

- **Model residency (§6.1):** first-utterance inference 347 ms vs median
  304 ms — the step-graph cache still builds per length bucket (server log:
  `built bucket Lk=16/32/48`), but against 35 s capped utterances the
  warm-up overhead (~40–90 ms per new bucket) is small relative to decode
  time. The Dec-12 run showed a larger relative gap (581 vs 141 ms) because
  its median utterance was shorter.
- **Determinism:** a fast-pace rerun of the same corpus produced the **same
  41 finals, byte-identical** (cross-pace determinism re-confirmed under the
  cap). The concatenated corpus text differs from the Dec-12 run for two
  documented reasons — the cap changes the inference windows (greedy decode
  sees different boundaries), and the supervisor now forces
  `--transcript-mode clean` (fillers dropped; binary default is verbatim).
  The 10 committed test assets still match their manifest goldens exactly.
- **Headroom:** decode runs 54–152× realtime on the M5 Pro; the §6.4 Pi 5
  projection (2–4 s per 5 s clip) remains the real gate — hardware
  verification is P5.1/P6.3.
- **Honesty note (§11.2):** the "gate-open → first partial → final" leg
  cannot be reported — there are no partials. The measured legs are
  gate-open → gate-close (`gate_ms`) → final (`e2e_ms`). Wall-clock legs are
  only printed at ≤1× pacing (batch pacing makes them queue/backlog
  artifacts — `1be80ec`).

## Reproduction

```
cd frontend/daemon
uv run atcaption-harness ../../releases/atc_lora_dataset_v7/test \
  --pacing 1.0 --latency-out /tmp/corpus-1x-latency.jsonl --strict
```

Wall clock ≈ 1092 s (audio-paced). `--pacing fast` produces the same 41
finals in ~9 s, but its e2e/gate numbers are not wall-clock honest — the
summary now says so explicitly (§6.4 verdict suppressed at batch pacing).