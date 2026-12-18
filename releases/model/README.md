# Final Model — ATCaption v9 (Cohere Transcribe 2 Nano LoRA)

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
- **Dataset:** `releases/atc_lora_dataset_v9/` — cumulative audited +
  cross-checked release: re-transcribed, human-cross-checked v1–v7 corpus
  (all 446 suspect clips reviewed; 212 corrected, 27 rejected), the Dec 11–12
  LiveATC + cockpit batch (KLGB, KMRY, KSNA, `261212_1042`), the Dec 14
  cockpit recording (`second_flight_audio_16k.wav`, 100% audited), and the
  Dec 7 KPBI ground audited clips. Only human-verified (`approved` + `edited`)
  clips; **1,425 train / 93.0 min**, 253-clip re-audited held-out test split
  (17.2 min). Zero LDC material; zero overlap with the frozen benchmarks.
- **Training:** LoRA r=64 / α=128 / dropout 0.05 on attention projections,
  3 epochs, batch 8 × grad-accum 2, lr 1e-4, seed 42, BatchNorm running-stats
  frozen, Apple Silicon MPS. **train_loss 0.3668**, **eval_loss 0.4709** —
  the shipped GGUF is the *best* checkpoint (epoch 2, `load_best_model_at_end`),
  not the final-epoch one (0.5204). Comparable eval_loss lineage: v8_all
  0.6237, v7 0.6301 (different held-out splits — see caveat below).
- **Run provenance** (adapter, merged HF, checkpoints, train summary):
  `models/runs/atc_v9_cohere/`. The `artifacts.*` paths inside
  `train_summary.json` point at that run directory (historical record); the two
  GGUFs were copied here.
- **Previous release (v8_all):** its GGUFs + train summary remain in
  `models/runs/atc_v8_all_cohere/` (same convention as the v7→v8_all move).

## Why v9 (vs v8_all)

Frozen-suite re-benchmark 2026-12-17, same binary (local build `229953ca`
v0.8.60), q8_0, generic+aircraft hotwords, clean mode, post-normalize, ATC-norm
scorer. Cold = decoder vocabulary only; ADS-B = separate tagged baselines with
location/ADS-B/session context at post-processing (`--post-format training`):

| Benchmark (ATC-norm) | v8_all cold | **v9 cold** | v8_all +ADS-B | **v9 +ADS-B** |
| --- | --- | --- | --- | --- |
| KPAO WER | 31.9% | **30.6%** | **28.9%** | 29.4% |
| KPAO num-err | 50.0% | **39.5%** | 36.8% | 36.8% |
| KPAO callsign | 45.5% | **50.0%** | 50.0% | 50.0% |
| E16 WER | 5.9% | **5.0%** | 5.0% | **4.7%** |
| E16 num-err | 7.8% | **6.1%** | 4.1% | 4.1% |
| E16 callsign | **100.0%** | 94.4% | **100.0%** | 94.4% |

Raw frozen-scorer WER tells the same story: KPAO 32.8% → 31.5%, E16 6.7% → 5.3%.
v9 wins every cold metric and both number-error metrics; the two honest
counterpoints are the single E16 callsign clip (100% → 94.4% = 1 of 18, while
exact-clip count still rises 16 → 18) and KPAO +ADS-B WER (+0.4 pt for v9).
Net: v9 is the better deployment artifact, and the number-robustness jump
(KPAO num-err −10.5 pt cold) is the largest single gain since v7.

**Methodology note (2026-12-17):** the CrispASR runtime biases on *every*
non-empty line of a hotword file — the shipped configs' `#` comment headers
were entering the trie as junk phrases. The shared CLI backend now strips
comments/blank lines (`crispasr_backend._hotword_phrases`), and the v8 figure
above (KPAO callsign 45.5%) is the clean-hotword recheck; the old "59.1%"
v8 KPAO callsign number was a comment-pollution artifact on one clip. The
daemon/draft pipelines always stripped comments, so product behavior is
unchanged. ADS-B baselines are kept as separate tagged artifacts
(`*_adsb_*`) and never mixed with cold baselines.

Full per-clip artifacts: `training/benchmarks/*/baselines/atc_v9_cohere_*`
(+ `atc_v8_all_cohere_*` comparison runs, `normalized/` rescores).

## Reproduce / retrain

```bash
.venv-cohere/bin/atcaption-train train \
  --dataset-dir releases/atc_lora_dataset_v9 \
  --base-model CohereLabs/cohere-transcribe-2.0-nano \
  --out-dir models/runs/atc_v9_cohere \
  --epochs 3 --export-gguf --gguf-quantize q8_0
```

(The shipped GGUF is the best-checkpoint export — the trainer's
`load_best_model_at_end=True` run produced it; a plain re-run reproduces the
same best checkpoint selection with seed 42.)

## Use (product stack)

Greedy decode + the hotword stack + deterministic post-normalization:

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

See PRD §4.3.1 (Whisper→Cohere decision record),
`models/runs/atc_v9_cohere/` + `docs/liveatc-data-harnessing.md`, and
`releases/atc_lora_dataset_v9/README.md` (dataset provenance).