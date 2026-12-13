# Latency baseline — dev machine (P2.2, §6.4/§11.2)

> **Superseded** by [`latency-baseline-2026-12-13.md`](latency-baseline-2026-12-13.md):
> this baseline predates the 35 s gate cap (`d7b183a`) — its merged sessions
> reached 515.7 s per utterance. Kept for history.

**Date:** 2026-12-12 · **Machine:** Apple M5 Pro (macOS, dev machine — *not* a Pi 5)
**Stack:** crispasr 0.8.58 server mode · `model-q8_0.gguf` (sha256 `8c97dbabdcff2817…`, 481 MiB / 504 MB) · atcaption-harness 0.1.0 @ `36c89a1` + P2.2
**Corpus:** `releases/atc_lora_dataset_v7/test/` — 266 clips, 1091.5 s audio
**Command:**

```
atcaption-harness ../../releases/atc_lora_dataset_v7/test \
  --pacing 1.0 --latency-out latency-baseline-2026-12-12.jsonl --strict
```

Directory mode = continuous "flight session": the gate merges across clips
(no gap pads), so 266 clips → **19 merged utterances** (1089.1 s of gated
audio). `gate_ms` therefore measures the whole merged utterance duration
(p50 ≈ 15 s); the §6.4-relevant metric is **e2e = gate-close → final**
("final transcript after end of transmission").

## Results (19 utterances)

| # | audio s | inference ms | e2e ms | decode ×RT |
|---|--------:|-------------:|-------:|-----------:|
| 1 | 36.5 | 578 | 581 | 63 |
| 2 | 515.7 | 2188 | 2201 | 236 |
| 3 | 14.0 | 123 | 123 | 114 |
| 4 | 3.5 | 68 | 69 | 51 |
| 5 | 202.5 | 994 | 999 | 204 |
| 6 | 16.1 | 148 | 151 | 109 |
| 7 | 27.2 | 207 | 210 | 131 |
| 8 | 13.9 | 113 | 116 | 124 |
| 9 | 12.1 | 124 | 125 | 97 |
| 10 | 15.6 | 141 | 141 | 111 |
| 11 | 5.5 | 75 | 76 | 72 |
| 12 | 7.4 | 89 | 89 | 84 |
| 13 | 4.0 | 71 | 71 | 57 |
| 14 | 19.1 | 158 | 159 | 120 |
| 15 | 68.2 | 387 | 388 | 176 |
| 16 | 8.3 | 96 | 96 | 86 |
| 17 | 59.7 | 402 | 402 | 149 |
| 18 | 55.8 | 449 | 456 | 124 |
| 19 | 4.0 | 70 | 71 | 57 |

**Percentiles** (raw rows: `latency-baseline-2026-12-12.jsonl`):

| metric | min | p50 | p90 | max |
|---|---:|---:|---:|---:|
| e2e (submit→final) | 69 ms | 141 ms | 999 ms | 2201 ms |
| inference (/inference wall) | 68 ms | 141 ms | 994 ms | 2188 ms |
| queue dwell | — | 0 ms | — | 0.17 ms |
| decode rate | 51× | 111× | 204× | 236× realtime |

Short utterances (≤ 10 s audio — closest to §6.4's "5 s transmission"):
**e2e 69–96 ms**. Queue dwell is negligible at 1× pacing: the worker keeps
up with everything; e2e ≈ inference time.

## §6.4 target comparison

| §6.4 metric | Target | Dev baseline | Verdict |
|---|---|---|---|
| Final after end of transmission | ≤ ~4 s (Pi 5 CPU, projected — hardware-unverified) | p90 **1.00 s**, max 2.20 s (515 s merged utterance); short clips 69–96 ms | **within target** on dev machine |
| Partial update cadence | perceived lag < ~2 s | **N/A** — CrispASR server mode decodes whole gated clips; no streaming partials exist in the current architecture | not measurable (design decision pending, §6) |
| UI event → display | < 100 ms | out of scope (Flutter side, P3) | pending P3 |

## Observations

- **Model residency (§6.1):** first utterance e2e 581 ms vs median 141 ms —
  the step-graph cache builds per length bucket on first inferences
  (visible in server log: `built bucket Lk=16/32/48`). The 2.2 s max e2e is
  the 515.7 s merged utterance (236× realtime), not a cache stall.
- **Determinism:** transcripts byte-identical to the P2.1 1× corpus run
  (cross-pace determinism re-confirmed: same 19 finals).
- **Headroom:** decode runs 51–236× realtime on the M5 Pro; the §6.4 Pi 5
  projection (2–4 s per 5 s clip) remains the real gate — hardware
  verification is P5.1/P6.3.
- **Honesty note (§11.2):** the "gate-open → first partial → final" leg
  cannot be reported — there are no partials. The measured legs are
  gate-open → gate-close (`gate_ms`) → final (`e2e_ms`).

## Reproduction

```
cd frontend/daemon
uv run atcaption-harness ../../releases/atc_lora_dataset_v7/test \
  --pacing 1.0 --latency-out /tmp/corpus-1x-latency.jsonl --strict
```

Wall clock ≈ 1093 s (audio-paced). `--pacing fast` produces the same
transcripts in ~7 s but its `gate_ms`/`e2e_ms` are not wall-clock honest —
use 1× for §6.4 baselines.