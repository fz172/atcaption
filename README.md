# ATCaption

Offline cockpit ATC radio transcriber — training data harnessing pipeline, model training/eval, and product inference stack.

**Current product model:** Cohere Transcribe 2 Nano LoRA (**v7**, license-clean) on the **CrispASR** runtime (GGUF `q8_0`, 481 MB) with inference-time hotword biasing + deterministic post-normalization. Decision record: PRD §4.3.1.

**Project Docs:** [PRD.md](PRD.md) | [LiveATC Data Harnessing Eng Doc](docs/liveatc-data-harnessing.md)

---

## Repository Structure

```text
atcaption/
├── PRD.md                                  # Product requirements, hardware BOM & roadmap
├── README.md                               # Setup, data workflow & product inference instructions
├── pyproject.toml                          # Python 3.11 package & dependency manifest
├── docs/
│   └── liveatc-data-harnessing.md          # Data pipeline architecture & QA design doc
├── src/atcaption/
│   ├── cli.py                              # CLI entrypoint (segment, transcribe, captions, compare, audit, benchmark, eval, train, export, package)
│   ├── metadata.py                         # LiveATC filename parser & generic radio prompt
│   ├── segmenter.py                        # ffmpeg decode + Silero VAD + -1 dBFS WAV writer
│   ├── normalize.py                        # Timestamp/bracket cleanup + ATC spoken-number harmonization
│   ├── airports.py                         # Airport index search + spoken-name derivation (hotword overlays)
│   ├── captions.py                         # YouTube auto-caption normalization & clip mapping
│   ├── audit.py                            # Local browser audio/transcript audit server
│   ├── eval.py                             # Aviation WER, number accuracy & callsign evaluator
│   ├── train.py                            # Apple Silicon MPS FP32 LoRA training & merging (Whisper + Cohere)
│   ├── export.py                           # Merged HF -> GGML/Q5_1/CT2 (Whisper) or CrispASR GGUF (Cohere)
│   ├── packager.py                         # Session-isolated Hugging Face AudioFolder packager
│   └── transcribers/
│       ├── base.py                         # Pluggable Transcriber ABC & TranscriptResult
│       ├── degeneration.py                 # Repetition-loop guard (default-on for CrispASR)
│       ├── faster_whisper_backend.py       # HF -> CTranslate2 converter + faster-whisper engine (teacher path)
│       ├── gemini_backend.py               # Optional Gemini multimodal audio adapter
│       ├── whisper_cpp_backend.py          # Local whisper-cli backend for GGML .bin verification
│       ├── moonshine_backend.py            # Moonshine edge ASR via HF Transformers
│       ├── cohere_backend.py               # Cohere Transcribe 2 via HF Transformers (needs 5.x venv)
│       └── crispasr_backend.py             # CrispASR GGUF CLI backend (product path; hotwords + guard)
├── scripts/
│   ├── run_backend_eval.py                 # Standalone eval runner for lean inference venvs
│   ├── rescore_pred.py                     # Re-score a pred CSV raw (frozen) or ATC-harmonized
│   ├── build_airport_index.py              # Build config/airport_coords.csv from OurAirports (public domain)
│   ├── find_airports.py                    # Airports near a lat/lon -> hotword overlay file
│   ├── compare_benchmarks.py               # Markdown comparison table across baseline JSONs
│   └── convert-cohere-asr-v2-to-gguf.py    # Upstream CrispASR HF -> GGUF converter (export path)
├── config/
│   ├── atc_hotwords.txt                    # Generic FAA/CTAF hotword vocabulary
│   ├── aircraft_airlines_hotwords.txt      # Aircraft types + airline callsigns (no location leakage)
│   └── airport_coords.csv                  # US airport -> lat/lon index (generated)
├── raw/                                    # Incoming raw .mp3 / .wav / .webm files (gitignored)
├── processed/                              # Archive of raw files after segmentation (gitignored)
├── models/                                 # CrispASR binary, cached teacher weights, LoRA runs & GGUFs (gitignored)
├── staging/                                # Training data workspace: segmented WAVs, manifests, drafts & audits (gitignored)
├── benchmarks/                             # Frozen held-out gold evaluation suites, never used for training (gitignored)
│   ├── cockpit_e16/                        # 28 San Martin cockpit 3.5mm clips (gold.csv + wavs/ + baselines/)
│   └── liveatc_kpao/                       # 20 Dec 7 KPAO LiveATC clips (gold.csv + wavs/ + baselines/)
└── releases/                               # Packaged Hugging Face AudioFolder datasets (gitignored)
    └── atc_lora_dataset_v7/                # Current license-clean release (v5 minus LDC94S14A clips)
```

### Training vs. Eval Separation
- **`staging/`** is strictly for **training data** being prepared, transcribed, and audited.
- **`benchmarks/`** holds **frozen, 100% human-audited held-out evaluation sets** (`gold.csv` + `wavs/` + `baselines/`). Once an audited session is promoted into `benchmarks/` via `atcaption benchmark`, remove that session's clips from `staging/` and never pass `benchmarks/` into `--train-csv`.

---

## Prerequisites & Setup

- **macOS** (Apple Silicon) with **`ffmpeg`** and **`uv`** installed (`ffmpeg` is used to decode `.mp3`/`.wav` audio streams to 16 kHz mono).
- **Python 3.11** (managed automatically by `uv`).

Two environments, because the Whisper teacher stack and the Cohere product stack need incompatible `transformers` major versions (core pin is `>=4.45,<5`):

```bash
# .venv — main pipeline (Silero VAD, faster-whisper teacher, audit UI, packager; transformers 4.x)
uv sync --python 3.11

# .venv-cohere — Cohere product stack (transformers 5.x): LoRA training + CrispASR/cohere eval.
# Install the package editable without deps (the <5 pin would conflict), then add the 5.x stack.
uv venv .venv-cohere --python 3.11
uv pip install -p .venv-cohere/bin/python -e . --no-deps
uv pip install -p .venv-cohere/bin/python \
  "transformers>=5,<6" torch peft accelerate soundfile numpy safetensors huggingface-hub

# Optional extras (main venv)
uv sync --python 3.11 --extra gemini      # Gemini multimodal backend (export GEMINI_API_KEY)
uv sync --python 3.11 --extra packaging   # HF datasets for AudioFolder validation

# CrispASR runtime binary (product STT engine; vendored at models/crispasr/, gitignored).
# The CrispASR backend itself is stdlib-only — this binary is its only requirement.
mkdir -p models/crispasr
curl -L -o /tmp/crispasr.tar.gz https://github.com/CrispStrobe/CrispASR/releases/download/v0.8.58/crispasr-macos-arm64.tar.gz
tar xzf /tmp/crispasr.tar.gz -C models/crispasr   # -> models/crispasr/crispasr (repo-convention path)

# Verify
uv run atcaption --help
.venv-cohere/bin/python -c "import atcaption; print('cohere venv OK')"
```

---

## Training Data Preparation Workflow

### Step 1: Collect Raw Audio (`raw/`)
Place raw recordings directly in `raw/` (no nested directory structure required):
- **LiveATC.net archives:** Keep LiveATC's original filenames (e.g., `KPAO2-Twr-Dec-07-2026-1600Z.mp3`). The pipeline automatically extracts `airport`, `mount`, `facility`, ISO `recording_date`, and `utc_time`.
- **Cockpit 3.5mm / video audio recordings:** Supported in `.wav`, `.mp3`, `.m4a`, `.flac`, `.webm`, `.opus`, `.ogg`, or `.mp4`.

> **Tip:** Keep audio from **separate recording days/sessions** isolated for your held-out `test/` set so controller voices, ATIS codes, and active runways do not leak into training.

---

### Step 2: Segment Speech with Silero VAD (`atcaption segment`)
Decodes raw audio, segments single radio transmissions using Silero VAD (`threshold=0.45`, `min_speech_ms=600`, `min_silence_ms=350`, `speech_pad_ms=180`), peak-normalizes each clip to `-1 dBFS`, and writes 16 kHz mono 16-bit PCM `.wav` clips plus `segments_manifest.csv` (appending new clips incrementally). Once segmented, processed input files are automatically moved out of `raw/` into `processed/` (disable with `--keep-raw`, customize target with `--processed-dir`, or replace the manifest with `--overwrite-manifest`).

```bash
# Segment all audio files in raw/ into staging/
uv run atcaption segment --raw-dir raw --out-dir staging

# Filter by airport code (repeatable)
uv run atcaption segment --raw-dir raw --out-dir staging --airport KPAO

# Segment a single cockpit recording into an isolated staging directory
# (--max-clip-sec 30.0 preserves full ATIS/AWOS broadcasts)
uv run atcaption segment \
  --input-file raw/GX010308_intercom_synced.wav \
  --out-dir staging/cockpit \
  --max-clip-sec 30.0
```

---

### Step 3: Generate Draft Transcripts (`atcaption transcribe`)
Runs a pluggable transcription backend over `segments_manifest.csv` using the generic US FAA radio prompt (`--prompt` overrides it with custom text). On Apple Silicon Macs, add `--device mps` with `faster-whisper` for ~4× faster inference. Output CSVs flush per clip so interrupted runs can resume with `--resume`.

```bash
# Recommended local US-ATC teacher (auto-downloads & converts HF model to CT2 int8 once)
uv run atcaption transcribe \
  --manifest staging/segments_manifest.csv \
  --backend faster-whisper \
  --model jeffreysuu/whisper-atc-finetuned \
  --airport KPAO \
  --out staging/drafts/jeffreysuu_kpao.csv

# Fast Whisper small.en baseline pass (matches Pi 5 target model size)
uv run atcaption transcribe \
  --manifest staging/cockpit/segments_manifest.csv \
  --backend faster-whisper \
  --model small.en \
  --out staging/cockpit/drafts/small_en_full.csv

# Stratified test sample across all source files (--limit + --sample-evenly)
uv run atcaption transcribe \
  --manifest staging/segments_manifest.csv \
  --backend faster-whisper \
  --model jeffreysuu/whisper-atc-finetuned \
  --airport KPAO \
  --limit 25 \
  --sample-evenly \
  --out staging/drafts/jeffreysuu_kpao_sample.csv

# Target specific timestamps or clip IDs (useful for cherry-picking radio clips)
uv run atcaption transcribe \
  --manifest staging/cockpit/segments_manifest.csv \
  --backend faster-whisper \
  --model jeffreysuu/whisper-atc-finetuned \
  --start-sec 190 --end-sec 230 \
  --out staging/cockpit/drafts/jeffreysuu_atis.csv

# Optional: Gemini audio backend (requires --extra gemini and GEMINI_API_KEY)
uv run atcaption transcribe \
  --manifest staging/segments_manifest.csv \
  --backend gemini \
  --model gemini-2.5-flash \
  --airport KPAO \
  --limit 25 \
  --sample-evenly \
  --out staging/drafts/gemini_kpao_sample.csv
```

---

### Step 4: Compare Backends Side-by-Side (`atcaption compare`)
Joins two draft CSVs on `clip_id` and prints normalized transcripts and latency side-by-side:

```bash
# 1. Compare two draft CSVs generated in staging/
uv run atcaption compare \
  staging/drafts/model_a.csv \
  staging/drafts/model_b.csv \
  --limit 25
```

---

### Step 4b: Use YouTube Auto-Captions as an Audit Reference (`atcaption captions`)

Some sources ship with pre-parsed caption files (e.g. the AirTrafficVisualised channel's `[MM:SS]`-timestamped Markdown). Two jobs:

1. **Normalize** letter-code forms to spoken NATO phonetics so they match the audited-corpus convention: N-registrations (`N86WT` → `November 86 Whiskey Tango`), standalone letters (`A` → `Alpha`; the pronoun `I` and abbreviations like `D.C.` are left alone), and optional ICAO codes via `--expand-codes` (`HPN` → `Hotel Papa November`).
2. **Map** the timestamped caption lines onto segmented clips (by `start_ms`/`end_ms` overlap) and write a draft-schema reference CSV usable by `atcaption audit --compare-csv` or `atcaption compare`.

```bash
# Normalize a caption file (writes <stem>-normalized.md next to the input)
uv run atcaption captions \
  --input raw/17-...-captions.md \
  --expand-codes HPN,KHN

# Then map the normalized captions onto the segmented manifest for audit comparison.
# Use --offset-sec when captions are relative to a longer source recording
# (clip_time = caption_time - offset). Default 0 assumes captions are clip-relative.
uv run atcaption captions \
  --input raw/17-...-captions-normalized.md \
  --no-normalize-md \
  --manifest staging/ifr_youtube_15_17/segments_manifest.csv \
  --source-match "17 —" \
  --out-csv staging/ifr_youtube_15_17/drafts/captions_reference.csv
```

Caption reference rows are merged by `clip_id`, so multiple sources can be appended into one reference CSV. Clips with no overlapping caption get an empty reference and are simply skipped in the audit comparison.

---

### Step 5: Human-in-the-Loop Audit (`atcaption audit`)
Launches a local browser UI (`http://127.0.0.1:8765`) to listen to each `.wav` clip, compare an optional second draft (`--compare-csv`), sort by lowest confidence or disagreement, and save verified edits atomically to `<input_stem>_audited.csv` (resumes automatically if restarted).

```bash
# Audit the IMC cockpit recording drafts
uv run atcaption audit \
  --input staging/flying_salesman_imc/drafts/jeffreysuu_imc.csv

# Audit with a second model's draft shown alongside for comparison
uv run atcaption audit \
  --input staging/drafts/jeffreysuu_draft.csv \
  --compare-csv staging/drafts/gemini_draft.csv
```

**Audit Rubric:**
- Keep **single radio transmissions** per clip; reject unintelligible audio or cockpit-only monologue.
- Write **spoken phonetics verbatim + consistent digits** (e.g., `213 Alpha November`, `runway 32`, `altimeter 30.18`).
- Omit timestamps and `[static]` tags (stripped automatically on save).
- **100% of `test/` clips** must be audited; prioritize `train/` clips by lowest `avg_logprob` and model disagreements.

---

### Step 6: Package Training Data OR Freeze a Benchmark (`atcaption package` / `benchmark`)

- **Training Dataset (`atcaption package`):** Filters out `reject` rows from audited training CSVs, assigns session-isolated `train/` and `test/` splits (`--test-ratio 0.15`), writes Hugging Face `AudioFolder` `metadata.csv`, and validates audio specs (16 kHz mono PCM16, `1.0–15.0s`), text normalization, file parity, and zero session leakage.
- **Held-Out Gold Benchmark (`atcaption benchmark`):** Copies audited `approved`/`edited` clips and optional baseline CSVs into a standalone `benchmarks/<name>/` directory (`gold.csv`, `wavs/`, `baselines/`), physically separated from `staging/`.

```bash
# Package audited training data into a Hugging Face AudioFolder release
uv run atcaption package \
  --input staging/flying_salesman_imc/drafts/jeffreysuu_imc_audited.csv \
  --staging-dir staging/flying_salesman_imc \
  --out-dir releases/atc_lora_dataset_v1 \
  --test-ratio 0.15

# Or freeze an audited session as a standalone held-out eval benchmark
uv run atcaption benchmark \
  --input staging/<eval_session>/drafts/<name>_audited.csv \
  --out-dir benchmarks/<benchmark_name> \
  --baseline staging/<eval_session>/drafts/<baseline>.csv
```

*(Note: `validate_audiofolder()` enforces `1.0–15.0 s` duration bounds; keep clips ≤ `15.0 s` during segmentation for LoRA training releases.)*

---

### Step 7: Evaluate Models & Prompts (`atcaption eval`)
Evaluates transcription accuracy against any human-audited gold CSV (`*_audited.csv`, filtering automatically to `approved` / `edited` rows with non-empty `final_transcription`). Supports two modes:
- **Offline CSV scoring (`--pred`, or omit to score `--gold`'s own draft column):** Fast zero-inference scoring of previously generated draft CSVs.
- **Live backend evaluation (`--backend` + `--model`):** Runs `faster-whisper` or `gemini` live across the gold clips with optional `--airport` or `--prompt` context, and optionally saves predictions (`--save-pred`) and structured JSON metrics (`--json-out`).

**Metrics Reported:**
- **WER & Exact-Match Clips:** Word Error Rate after normalizing commas/hyphens in digits and aviation variants (`juliett`/`juliet`, `niner`/`nine`, `x-ray`/`xray`).
- **Number Error Rate & Digit-Exact Clip Rate:** Edit distance across numeric tokens (including decimals like `30.18`) and fraction of number-bearing clips with zero numeric errors, plus per-clip mismatch details.
- **Callsign Accuracy:** Recall of US GA callsigns (`digits + 1–3 NATO phonetic words`, excluding UTC timestamps like `1807 zulu weather`), plus missed callsign details.
- **Avg Latency & Worst Clips:** Mean inference time per clip and the top `--show-errors` (default `10`) highest-WER clips.

**Key Options:**
- `--gold <path>` *(required)*: Audited gold CSV (`*_audited.csv`).
- `--pred <path>`: Existing prediction CSV to score (omit both `--pred` and `--backend` to score `--gold`'s own primary draft).
- `--backend {faster-whisper,gemini}` & `--model <id>`: Run a backend live over the gold clips (accepts HF repo IDs, local CT2 directories, Whisper sizes like `small.en`, or Gemini models).
- `--airport <code>` / `--prompt "<text>"`: Live eval applies the generic US FAA `DEFAULT_PROMPT` (airport code is metadata only — prompts stay airport-agnostic by design); `--prompt` overrides it with custom text.
- `--staging-dir <path>`: Root containing `wavs/` (auto-inferred if omitted).
- `--save-pred <path>` / `--json-out <path>`: Save live predictions CSV and/or JSON report.
- `--show-errors <N>`: Number of worst-WER clips to display (`0` for summary only).

```bash
# 1. Score an existing baseline CSV against a frozen benchmark
uv run atcaption eval \
  --gold benchmarks/cockpit_e16/gold.csv \
  --pred benchmarks/cockpit_e16/baselines/small_en_default.csv

# 2. Score a benchmark's own primary draft column
uv run atcaption eval \
  --gold benchmarks/liveatc_kpao/gold.csv \
  --show-errors 5

# 3. Run a live prompted faster-whisper eval on frozen cockpit clips
uv run atcaption eval \
  --gold benchmarks/cockpit_e16/gold.csv \
  --backend faster-whisper \
  --model small.en \
  --airport E16 \
  --prompt "San Martin Airport (E16): San Martin traffic, San Martin Airport automated weather observation, dew point, altimeter 3018, runway 32, Experimental 532 Sierra Lima, Cessna 213 Alpha November, high speed taxi test." \
  --save-pred benchmarks/cockpit_e16/baselines/small_en_prompted.csv

# 4. Run a live Gemini audio eval on frozen KPAO clips (requires --extra gemini)
uv run atcaption eval \
  --gold benchmarks/liveatc_kpao/gold.csv \
  --backend gemini \
  --model gemini-2.5-flash \
  --airport KPAO \
  --save-pred benchmarks/liveatc_kpao/baselines/gemini_kpao_eval.csv
```

---

### Step 8: Train LoRA & Export to `whisper.cpp` `Q5_1` (`atcaption train` / `export`)
Fine-tunes `openai/whisper-small.en` using FP32 LoRA (`r=64, alpha=128`) on Apple Silicon PyTorch MPS (`dataloader_num_workers=0`), merges adapters via `merge_and_unload()`, converts to GGML, and quantizes to **`Q5_1`** (~181–190 MB — identical weights to Raspberry Pi 5 runtime).

```bash
# Train from a packaged Hugging Face AudioFolder dataset (train/ + test/)
uv run atcaption train \
  --dataset-dir releases/atc_lora_dataset_v1 \
  --base-model openai/whisper-small.en \
  --out-dir models/runs/small_en_atc_v1 \
  --epochs 3 \
  --quantize q5_1

# Or train directly from audited staging CSVs while evaluating on a frozen benchmark
uv run atcaption train \
  --train-csv staging/flying_salesman_imc/drafts/jeffreysuu_imc_audited.csv \
  --eval-csv benchmarks/cockpit_e16/gold.csv \
  --out-dir models/runs/small_en_atc_v1 \
  --quantize q5_1

# Evaluate the exported Q5_1 GGML binary directly via whisper-cli
uv run atcaption eval \
  --gold benchmarks/cockpit_e16/gold.csv \
  --backend whisper-cpp \
  --model models/runs/small_en_atc_v1/ggml-model-q5_1.bin \
  --airport E16

# Re-export or re-quantize an existing merged HF checkpoint standalone
uv run atcaption export \
  --hf-dir models/runs/small_en_atc_v1/merged_hf \
  --out-dir models/runs/small_en_atc_v1 \
  --quantize q5_1 \
  --export-ct2
```

---

## Current Baseline Benchmarks

Measured against our human-audited gold samples before LoRA fine-tuning:

| Audio Source | Model / Prompt | WER | Number Error Rate | Callsign Accuracy | Latency |
| :--- | :--- | :---: | :---: | :---: | :---: |
| Real Cockpit 3.5mm (28 San Martin clips) | `small.en` *(default prompt)* | **33.1%** | 14.6% (16/22 exact) | 11.1% (2/18) | 1.12s/clip |
| Real Cockpit 3.5mm (28 San Martin clips) | `jeffreysuu/whisper-atc-finetuned` *(default prompt)* | **15.0%** | 12.5% (16/22 exact) | 88.9% (16/18) | 5.97s/clip |
| Real Cockpit 3.5mm (28 San Martin clips) | `small.en` *(San Martin + active callsigns prompt)* | **8.9%** | 10.4% (18/22 exact) | 100.0% (18/18) | 1.03s/clip |
| LiveATC KPAO (20 clips, 8–16 kbps) | `jeffreysuu/whisper-atc-finetuned` *(KPAO prompt)* | **26.9%** | 42.4% (9/19 exact) | 40.9% (9/22) | 6.28s/clip |
| LiveATC KPAO (20 clips, 8–16 kbps) | `gemini-2.5-flash` *(KPAO prompt)* | **37.8%** | 42.4% (9/19 exact) | 45.5% (10/22) | 1.20s/clip |

## Next Milestones (In Progress)
1. **Training Data Expansion** — Gather `1.5–3 hours` of active speech from higher-bitrate (16+ kbps) Bay Area GA LiveATC feeds and cockpit recordings (separate day held out for `test/`).
2. **LoRA Training & PoC Go/No-Go Gate** — Run `atcaption train` on the expanded dataset and score the exported `ggml-model-q5_1.bin` via `atcaption eval --backend whisper-cpp` (`>85%` callsign accuracy, zero digit transpositions, zero silence hallucinations).
3. **Cockpit UI & Pi 5 Bring-Up** — Build the high-contrast display UI + regex clearance highlighter and deploy to Raspberry Pi 5.
