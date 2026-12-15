# Final Model — ATCaption v8_all (Cohere Transcribe 2 Nano LoRA)

This directory holds the **final, deployable model artifact** for the product STT
path. It is intentionally separate from `models/runs/` (training provenance) and
from `releases/atc_lora_dataset_*` (training datasets).

| File | Role |
| --- | --- |
| `model-q8_0.gguf` | **Deployment artifact** — CrispASR GGUF, q8_0 (~481 MiB / 504 MB, ~0.7 GB RSS warm). Use this on the Raspberry Pi 5 / desktop. |
| `model-f16.gguf` | Alternative fp16 GGUF (~876 MiB / 919 MB) — only if q8_0 quality is ever insufficient. |
| `train_summary.json` | Training run record (config, loss, artifact paths as they were at training time). |

## Provenance

- **Base model:** `CohereLabs/cohere-transcribe-2.0-nano` (Apache 2.0)
- **Dataset:** `releases/atc_lora_dataset_v8_all/` — cumulative: v7 train
  (1,004 clips, LDC-free) + v8 Dec-11-2026 batch train (194 clips: KLGB, KMRY,
  cockpit `261212_1042`) = **1,198 train / 79.8 min**, plus v7's 266-clip test
  split frozen as held-out (18.2 min). The v8 KSNA test session stays held out
  of v8_all (it is `atc_v8_batch`'s test set). No LDC material.
- **Training:** LoRA r=64 / α=128 / dropout 0.05 on attention projections,
  3 epochs, batch 8 × grad-accum 2, lr 1e-4, seed 42, BatchNorm running-stats
  frozen, Apple Silicon MPS. **eval_loss 0.6237** on the same frozen 266-clip
  test as v7 (comparable: v7 0.6301, v6 0.6599, base 1.1388).
- **Run provenance** (adapter, merged HF, checkpoints, train summary):
  `models/runs/atc_v8_all_cohere/`. The `artifacts.*` paths inside
  `train_summary.json` point at that run directory (historical record); the two
  GGUFs were copied here.
- **Previous release (v7):** its GGUFs + train summary were moved back to
  `models/runs/atc_v7_cohere/` when v8_all shipped.

## Why v8_all (batch-vs-all comparison)

The Dec-11 batch was also trained standalone (`atc_v8_batch_cohere`, 194 clips,
identical recipe/seed) to test whether the new batch alone suffices. It does
not — the cumulative model wins every frozen-benchmark metric (frozen scorer,
generic+aircraft hotwords, clean mode, q8_0):

| Model | KPAO WER | E16 WER |
| --- | --- | --- |
| v7 | 33.6% | 12.0% |
| v8_batch (batch only) | 35.3% | 8.6% |
| **v8_all (cumulative)** | **32.8%** | **6.7%** |

v8_batch's E16 gain over v7 is cockpit-domain transfer (its 110 cockpit-intercom
clips), verified leakage-free: the E16 source recording and v8's cockpit source
are different files (size/duration/bit-depth/md5), and no benchmark gold clip
appears in any split. Details: `docs/liveatc-data-harnessing.md` (v8 bullet) and
the local `training/benchmarks/*/baselines/atc_v8_*` artifacts.

## Reproduce / retrain

```bash
.venv-cohere/bin/atcaption-train train \
  --dataset-dir releases/atc_lora_dataset_v8_all \
  --base-model CohereLabs/cohere-transcribe-2.0-nano \
  --out-dir models/runs/atc_v8_all_cohere \
  --epochs 3 --export-gguf --gguf-quantize q8_0
```

## Use (product stack)

Greedy decode + the three-file hotword stack + deterministic post-normalization:

```bash
atcaption transcribe --backend crispasr \
  --model releases/model/model-q8_0.gguf \
  --hotwords-file config/atc_hotwords.txt \
  --hotwords-file config/aircraft_airlines_hotwords.txt \
  --hotwords-file <airport_overlay.txt> \
  --beam-size 1 --post-normalize
```

The Raspberry Pi frontend (`frontend/`) is the production consumer of this
artifact: the daemon resolves the model at
`releases/model/model-q8_0.gguf` (`frontend/daemon/src/atcaption_daemon/launch.py`,
`DEFAULT_MODEL`). Restart the daemon / `dev.sh` to pick up a new artifact.

## Frozen-benchmark results (q8_0, generic+aircraft hotwords, clean mode)

No location overlay, so these runs stay comparable with the frozen generic-vocab
baselines. "raw" = frozen scorer (no ATC harmonization) on post-processed text;
"ATC-norm" = current scorer.

| Benchmark | WER (raw) | WER (ATC-norm) | Callsign | Num-err |
| --- | --- | --- | --- | --- |
| KPAO (LiveATC tower/ground) | 32.8% | 31.9% | 45.5% | 45.5% |
| E16 (San Martin cockpit) | 6.7% | 5.9% | 100.0% | 14.6% |

Model-only (raw model output, frozen scorer) is identical for both benchmarks
(KPAO 32.8%, E16 6.7%) — the production post-processor is near-WER-neutral under
the frozen scorer (see the v8 doc bullet). Full per-clip artifacts:
`training/benchmarks/*/baselines/atc_v8_all_cohere_q8_hwair_clean_*`.

See PRD §4.3.1 (Whisper→Cohere decision record) and
`models/runs/atc_v8_all_cohere/` + `docs/liveatc-data-harnessing.md`.
