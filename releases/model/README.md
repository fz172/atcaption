# Final Model — ATCaption v7 (Cohere Transcribe 2 Nano LoRA)

This directory holds the **final, deployable model artifact** for the product STT
path. It is intentionally separate from `models/runs/` (training provenance) and
from `releases/atc_lora_dataset_*` (training datasets).

| File | Role |
| --- | --- |
| `model-q8_0.gguf` | **Deployment artifact** — CrispASR GGUF, q8_0 (~481 MB, ~0.7 GB RSS warm). Use this on the Raspberry Pi 5 / desktop. |
| `model-f16.gguf` | Alternative fp16 GGUF (~918 MB) — only if q8_0 quality is ever insufficient. |
| `train_summary.json` | Training run record (config, loss, artifact paths as they were at training time). |

## Provenance

- **Base model:** `CohereLabs/cohere-transcribe-2.0-nano` (Apache 2.0)
- **Dataset:** `releases/atc_lora_dataset_v7/` — license-clean (LDC94S14A removed),
  1,004 train clips / 67.5 min + 266-clip held-out test.
- **Training:** LoRA r=64 / α=128 / dropout 0.05 on attention projections,
  3 epochs, batch 8 × grad-accum 2, lr 1e-4, seed 42, BatchNorm running-stats
  frozen, Apple Silicon MPS. **eval_loss 0.6301** (base 1.1388, v6 0.6599).
- **Run provenance** (adapter, merged HF, checkpoints, benchmark logs, train log):
  `models/runs/atc_v7_cohere/`. The `artifacts.*` paths inside `train_summary.json`
  point at that run directory (historical record); the two GGUFs were moved here.

## Reproduce / retrain

```bash
.venv-cohere/bin/atcaption-train train \
  --dataset-dir releases/atc_lora_dataset_v7 \
  --base-model CohereLabs/cohere-transcribe-2.0-nano \
  --out-dir models/runs/atc_v7_cohere \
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
  --beam-size 1 --transcript-mode clean --post-normalize
```

The Raspberry Pi frontend (`frontend/`) is the production consumer of this artifact.

## Frozen-benchmark results (product config, clean mode, q8_0)

| Benchmark | WER (raw) | WER (ATC-norm) | Callsign | Num-err |
| --- | --- | --- | --- | --- |
| KPAO (LiveATC tower/ground) | 33.6% | 33.2% | 40.9% | 30.3% |
| E16 (San Martin cockpit) | 10.6% | 9.8% | 94.4% | 18.8% |

See PRD §4.3.1 (Whisper→Cohere decision record) and `models/runs/atc_v7_cohere/benchmark_logs/`.
