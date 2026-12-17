# training/ — Model Tuning Pipeline (dev-time only)

Everything here is **development-time**: building the training dataset, fine-tuning
the LoRA, exporting the GGUF, and benchmarking against the frozen suites. None of
it ships to the Raspberry Pi — production uses the shared `src/atcaption` package,
`config/`, and the final model in `releases/model/`.

This directory is its own installable distribution (`atcaption-training`) providing
the **`atcaption-train`** CLI. The dependency runs one way only: `atcaption-train`
imports the shared `atcaption` package — never the reverse.

The dataset-pipeline design (stages 1–6, QA, licensing) is documented in
[docs/liveatc-data-harnessing.md](../docs/liveatc-data-harnessing.md); the product
model decision record is PRD §4.3.1.

## Layout

```
training/
├── pyproject.toml        # atcaption-training distribution (console script: atcaption-train)
├── cli.py                # atcaption-train CLI: segment/fetch-adsb/transcribe/captions/compare/
│                         #   package/audit/eval/train/export/benchmark
├── __main__.py           # `python -m training ...` alternative entry point
├── adsb.py               # Historical ADS-B trace fetcher + spacetime/altitude filtering
├── draft_pipeline.py     # Latest-release CrispASR draft pipeline (hotwords, ADS-B, PP)
├── train.py              # LoRA training + merge + export (Whisper & Cohere families)
├── export.py             # merged HF -> GGML/Q5_1/CT2 (Whisper) or CrispASR GGUF (Cohere)
├── packager.py           # session-isolated Hugging Face AudioFolder packaging + QA
├── segmenter.py          # ffmpeg decode + Silero VAD slicing (dataset creation only)
├── captions.py           # YouTube auto-caption normalization -> reference drafts
├── eval.py               # aviation WER / number-error / callsign scorer + benchmark promotion
├── audit.py              # local browser UI for listening to + auditing draft transcripts
├── transcribers/         # teacher / eval ASR backends (faster-whisper, whisper.cpp,
│                         #   Moonshine, Gemini, Cohere-HF) + create_teacher_transcriber
│                         #   factory; crispasr delegates to the shared package.
└── scripts/
    ├── fetch_adsb.py            # Standalone wrapper for `atcaption-train fetch-adsb`
    ├── run_backend_eval.py      # frozen-benchmark eval, minimal-dependency runner
    ├── rescore_pred.py          # re-score a pred CSV: frozen (raw) or ATC-harmonized
    ├── compare_benchmarks.py    # markdown comparison table across baseline JSONs
    ├── smoke_cohere_lora.py     # LoRA mechanics smoke test (train/merge/parity)
    └── convert-cohere-asr-v2-to-gguf.py  # upstream CrispASR HF -> GGUF converter
```

## Environments

Two venvs, because the Whisper teacher stack and the Cohere product stack need
incompatible `transformers` major versions:

- `.venv` — main pipeline (Silero VAD, faster-whisper teacher, audit UI, packager), `transformers` 4.x.
- `.venv-cohere` — Cohere LoRA training + CrispASR/cohere eval, `transformers` 5.x.

This directory is a uv workspace member, so the main `.venv` gets all workspace packages
(`atcaption`, `atcaption-training`, `atcaption-daemon`) from one command (`--all-packages`);
`.venv-cohere` is built manually and installs the training package with `--no-deps` so
the pinned 5.x stack is not re-resolved:

```bash
uv sync --python 3.11 --all-packages                              # .venv (all workspace packages)
uv pip install -p .venv-cohere/bin/python -e training/ --no-deps  # .venv-cohere
```

Full setup instructions (shared package, extras, CrispASR binary) are in the
top-level [README.md](../README.md).

## Data & model workspace

The training-data working directories live **under `training/`** (gitignored local artifacts,
referenced by repo-root-relative CLI defaults). Two cross-cutting artifact dirs stay at the repo
root because production also consumes them:

| Dir | Purpose |
| --- | --- |
| `training/raw/` | Incoming raw `.mp3`/`.wav`/`.webm` archives (LiveATC + cockpit) |
| `training/processed/` | Raw files archived after segmentation |
| `training/staging/` | Active training-data workspace: segmented WAVs, manifests, drafts, audits |
| `training/benchmarks/` | **Frozen** held-out gold eval suites — eval-only, **never trained on** |
| `models/` *(repo root)* | CrispASR binary, cached teacher weights, LoRA run provenance |
| `releases/` *(repo root)* | Dataset releases + the final deployable model (`releases/model/`) |

> **Benchmark hygiene:** `training/benchmarks/` is frozen and 100% human-audited. Never pass a
> benchmark into `--train-csv` / `--dataset-dir`; promoting a session into it is one-way
> (`atcaption-train benchmark`), and the clips should then be removed from `training/staging/`.

## Training Data Preparation & Model Workflow

Run every command from the **repo root**. Steps 1–7 use the main `.venv` (`uv run atcaption-train`);
step 8 (LoRA training) uses the `.venv-cohere` 5.x stack (`.venv-cohere/bin/atcaption-train`).

### Step 1: Collect Raw Audio (`training/raw/`)
Place raw recordings directly in `training/raw/` (no nested directory structure required):
- **LiveATC.net archives:** Keep LiveATC's original filenames (e.g., `KPAO2-Twr-Dec-07-2026-1600Z.mp3`). The pipeline automatically extracts `airport`, `mount`, `facility`, ISO `recording_date`, and `utc_time`. Both naming generations are supported: legacy `KPAO2-Twr-Dec-07-2026-1600Z.mp3` and current `KLGB1-ES-Twr1-119.400-Dec-11-2026-1830Z.mp3` / `KMRY-Dec-11-2026-1800Z.mp3` (facility segment optional, dots allowed in frequency fields; missing facility records as `UNKNOWN`).
- **Cockpit 3.5mm / video audio recordings:** Supported in `.wav`, `.mp3`, `.m4a`, `.flac`, `.webm`, `.opus`, `.ogg`, or `.mp4`.

> **Tip:** Keep audio from **separate recording days/sessions** isolated for your held-out `test/` set so controller voices, ATIS codes, and active runways do not leak into training.

### Step 2: Segment Speech with Silero VAD (`atcaption-train segment`)
Decodes raw audio, segments single radio transmissions using Silero VAD (`threshold=0.45`, `min_speech_ms=600`, `min_silence_ms=350`, `speech_pad_ms=180`), peak-normalizes each clip to `-1 dBFS`, and writes 16 kHz mono 16-bit PCM `.wav` clips plus `segments_manifest.csv` (appending new clips incrementally). Once segmented, processed input files are automatically moved out of `training/raw/` into `training/processed/` (disable with `--keep-raw`, customize target with `--processed-dir`, or replace the manifest with `--overwrite-manifest`).

```bash
# Segment all audio files in training/raw/ into training/staging/
uv run atcaption-train segment --raw-dir training/raw --out-dir training/staging

# Filter by airport code (repeatable)
uv run atcaption-train segment --raw-dir training/raw --out-dir training/staging --airport KPAO

# Segment a single cockpit recording into an isolated staging directory
# (--max-clip-sec 30.0 preserves full ATIS/AWOS broadcasts)
uv run atcaption-train segment \
  --input-file training/raw/GX010308_intercom_synced.wav \
  --out-dir training/staging/cockpit \
  --max-clip-sec 30.0
```

### Step 2b (Optional): Pull Historical ADS-B Traffic (`atcaption-train fetch-adsb`)
Downloads and filters historical ADS-B traces from the public `adsblol/globe_history_<YYYY>` daily archives on GitHub (no API key required; daily archives publish after UTC midnight) into a compact JSON cache for `atcaption-train transcribe --adsb`. Archives are streamed directly through `curl` + `tarfile` with zero raw extraction to disk, deduplicating across multi-airport / multi-day queries so each daily tar archive is streamed once.

**What it filters to keep the cache compact and relevant for ATC callsign repair:**
- **Location & time:** Within `--radius-nm` (default `20` nm) of each airport in `config/airport_coords.csv` (or explicit `--lat`/`--lon`) during the recording window `± --pad-min` (default `10` min).
- **Altitude ceiling:** Drops targets strictly above `--max-alt-ft` (default `18000` ft MSL — excludes Class A cruise overflights that crowd the 30-callsign hotlist; pass `--max-alt-ft 0` for enroute/Center audio).
- **Identifiable tracks only:** Drops anonymous ADS-B targets with neither a `flight` callsign nor tail `reg`, and downsamples track points to `--sample-interval-sec` (default `15` s).

```bash
# 1. Batch mode: derive all (airport, date) windows automatically from segments_manifest.csv
#    (streams each UTC day once; writes training/staging/dec11_2026_batch/adsb_traces.json)
uv run atcaption-train fetch-adsb \
  --manifest training/staging/dec11_2026_batch/segments_manifest.csv

# 2. Single LiveATC recording (infers airport, UTC start, and duration from filename/audio)
uv run atcaption-train fetch-adsb \
  --audio training/raw/KPAO2-Twr-Dec-07-2026-1600Z.mp3 \
  --out training/staging/adsb_kpao_20261207.json

# 3. Single airport code (or --lat/--lon) + explicit UTC window
uv run atcaption-train fetch-adsb \
  --airport KE16 \
  --utc-start 2026-12-14T19:00:00Z \
  --duration-min 60 \
  --out training/staging/adsb_ke16_20261214.json

# 4. Include cockpit recordings whose manifest rows have UNKNOWN airport / date / time
uv run atcaption-train fetch-adsb \
  --manifest training/staging/cockpit/segments_manifest.csv \
  --default-airport KE16 \
  --default-utc-start 2026-12-12T18:42:00Z

# Or run the standalone script wrapper directly:
uv run python training/scripts/fetch_adsb.py \
  --lat 37.0816 --lon -121.5970 --utc-start 2026-12-14T19:00:00Z --utc-end 2026-12-14T20:00:00Z \
  --out training/staging/adsb_e16.json
```

### Step 3: Generate Draft Transcripts (`atcaption-train transcribe`)
Defaults to the **latest released CrispASR model** (`releases/model/model-q8_0.gguf`, reading metadata from `releases/model/train_summary.json`) served persistently over HTTP with per-airport 5-layer hotwords from `config/`, chronological rolling session callsign memory, optional historical `--adsb` traces (from Step 2b), and training-compatible post-processing (`--post-format training`, disabling `callsign_taxiway_compact` and `altimeter_format`). Output CSVs flush per clip so interrupted runs can resume with `--resume`.

```bash
# Default: latest released CrispASR model + config/ 5-layer hotwords + training post-processing
uv run atcaption-train transcribe \
  --manifest training/staging/dec11_2026_batch/segments_manifest.csv

# With optional historical ADS-B traces from Step 2b
# (+ --default-airport / --default-utc-start if cockpit rows have UNKNOWN metadata)
uv run atcaption-train transcribe \
  --manifest training/staging/dec11_2026_batch/segments_manifest.csv \
  --default-airport KE16 \
  --default-utc-start 2026-12-12T18:42:00Z \
  --adsb training/staging/dec11_2026_batch/adsb_traces.json \
  --out training/staging/dec11_2026_batch/drafts/v8_all_dec11.csv

# Optional secondary comparison backend (e.g., faster-whisper ATC model for --compare-csv)
uv run atcaption-train transcribe \
  --manifest training/staging/segments_manifest.csv \
  --backend faster-whisper \
  --model jeffreysuu/whisper-atc-finetuned \
  --airport KPAO \
  --out training/staging/drafts/jeffreysuu_kpao.csv

# Stratified test sample across all source files (--limit + --sample-evenly)
uv run atcaption-train transcribe \
  --manifest training/staging/segments_manifest.csv \
  --backend faster-whisper \
  --model jeffreysuu/whisper-atc-finetuned \
  --airport KPAO \
  --limit 25 \
  --sample-evenly \
  --out training/staging/drafts/jeffreysuu_kpao_sample.csv

# Target specific timestamps or clip IDs (useful for cherry-picking radio clips)
uv run atcaption-train transcribe \
  --manifest training/staging/cockpit/segments_manifest.csv \
  --backend faster-whisper \
  --model jeffreysuu/whisper-atc-finetuned \
  --start-sec 190 --end-sec 230 \
  --out training/staging/cockpit/drafts/jeffreysuu_atis.csv

# Optional: Gemini audio backend (requires --extra gemini and GEMINI_API_KEY)
uv run atcaption-train transcribe \
  --manifest training/staging/segments_manifest.csv \
  --backend gemini \
  --model gemini-2.5-flash \
  --airport KPAO \
  --limit 25 \
  --sample-evenly \
  --out training/staging/drafts/gemini_kpao_sample.csv
```

### Step 4: Compare Backends Side-by-Side (`atcaption-train compare`)
Joins two draft CSVs on `clip_id` and prints normalized transcripts and latency side-by-side:

```bash
uv run atcaption-train compare \
  training/staging/drafts/model_a.csv \
  training/staging/drafts/model_b.csv \
  --limit 25
```

### Step 4b: Use YouTube Auto-Captions as an Audit Reference (`atcaption-train captions`)

Some sources ship with pre-parsed caption files (e.g. the AirTrafficVisualised channel's `[MM:SS]`-timestamped Markdown). Two jobs:

1. **Normalize** letter-code forms to spoken NATO phonetics so they match the audited-corpus convention: N-registrations (`N86WT` → `November 86 Whiskey Tango`), standalone letters (`A` → `Alpha`; the pronoun `I` and abbreviations like `D.C.` are left alone), and optional ICAO codes via `--expand-codes` (`HPN` → `Hotel Papa November`).
2. **Map** the timestamped caption lines onto segmented clips (by `start_ms`/`end_ms` overlap) and write a draft-schema reference CSV usable by `atcaption-train audit --compare-csv` or `atcaption-train compare`.

```bash
# Normalize a caption file (writes <stem>-normalized.md next to the input)
uv run atcaption-train captions \
  --input training/raw/17-...-captions.md \
  --expand-codes HPN,KHN

# Then map the normalized captions onto the segmented manifest for audit comparison.
# Use --offset-sec when captions are relative to a longer source recording
# (clip_time = caption_time - offset). Default 0 assumes captions are clip-relative.
uv run atcaption-train captions \
  --input training/raw/17-...-captions-normalized.md \
  --no-normalize-md \
  --manifest training/staging/ifr_youtube_15_17/segments_manifest.csv \
  --source-match "17 —" \
  --out-csv training/staging/ifr_youtube_15_17/drafts/captions_reference.csv
```

Caption reference rows are merged by `clip_id`, so multiple sources can be appended into one reference CSV. Clips with no overlapping caption get an empty reference and are simply skipped in the audit comparison.

### Step 5: Human-in-the-Loop Audit (`atcaption-train audit`)
Launches a local browser UI (`http://127.0.0.1:8765`) to listen to each `.wav` clip, compare an optional second draft (`--compare-csv`), sort by lowest confidence or disagreement, and save verified edits atomically to `<input_stem>_audited.csv` (resumes automatically if restarted).

```bash
# Audit the IMC cockpit recording drafts
uv run atcaption-train audit \
  --input training/staging/flying_salesman_imc/drafts/jeffreysuu_imc.csv

# Audit with a second model's draft shown alongside for comparison
uv run atcaption-train audit \
  --input training/staging/drafts/jeffreysuu_draft.csv \
  --compare-csv training/staging/drafts/gemini_draft.csv
```

**Audit Rubric:**
- Keep **single radio transmissions** per clip; reject unintelligible audio or cockpit-only monologue.
- Write **spoken phonetics verbatim + consistent digits** (e.g., `213 Alpha November`, `runway 32`, `altimeter 30.18`).
- Omit timestamps and `[static]` tags (stripped automatically on save).
- **100% of `test/` clips** must be audited; prioritize `train/` clips by lowest `avg_logprob` and model disagreements.

### Step 6: Package Training Data OR Freeze a Benchmark (`atcaption-train package` / `benchmark`)

- **Training Dataset (`atcaption-train package`):** Filters out `reject` rows from audited training CSVs, assigns session-isolated `train/` and `test/` splits (`--test-ratio 0.15`), writes Hugging Face `AudioFolder` `metadata.csv`, and validates audio specs (16 kHz mono PCM16, `1.0–15.0s`), text normalization, file parity, and zero session leakage.
- **Held-Out Gold Benchmark (`atcaption-train benchmark`):** Copies audited `approved`/`edited` clips and optional baseline CSVs into a standalone `training/benchmarks/<name>/` directory (`gold.csv`, `wavs/`, `baselines/`), physically separated from `training/staging/`.

```bash
# Package audited training data into a Hugging Face AudioFolder release
uv run atcaption-train package \
  --input training/staging/flying_salesman_imc/drafts/jeffreysuu_imc_audited.csv \
  --staging-dir training/staging/flying_salesman_imc \
  --out-dir releases/atc_lora_dataset_v7 \
  --test-ratio 0.15

# Or freeze an audited session as a standalone held-out eval benchmark
uv run atcaption-train benchmark \
  --input training/staging/<eval_session>/drafts/<name>_audited.csv \
  --out-dir training/benchmarks/<benchmark_name> \
  --baseline training/staging/<eval_session>/drafts/<baseline>.csv
```

*(Note: `validate_audiofolder()` enforces `1.0–15.0 s` duration bounds; keep clips ≤ `15.0 s` during segmentation for LoRA training releases.)*

### Step 7: Evaluate Models & Prompts (`atcaption-train eval`)
Evaluates transcription accuracy against any human-audited gold CSV (`*_audited.csv`, filtering automatically to `approved` / `edited` rows with non-empty `final_transcription`). Supports two modes:
- **Offline CSV scoring (`--pred`, or omit to score `--gold`'s own draft column):** Fast zero-inference scoring of previously generated draft CSVs.
- **Live backend evaluation (`--backend` + `--model`):** Runs any pluggable backend live across the gold clips — the product path is `crispasr` (also `cohere-transcribe`, `faster-whisper`, `gemini`, `whisper-cpp`, `moonshine`) — with optional `--airport`/`--prompt` context, and optionally saves predictions (`--save-pred`) and structured JSON metrics (`--json-out`).

**Metrics Reported:**
- **WER & Exact-Match Clips:** Word Error Rate after normalizing commas/hyphens in digits and aviation variants (`juliett`/`juliet`, `niner`/`nine`, `x-ray`/`xray`). The scorer applies ATC-domain harmonization (`normalize_atc`) by default; `training/scripts/rescore_pred.py --raw` reproduces the frozen pre-normalization methodology.
- **Number Error Rate & Digit-Exact Clip Rate:** Edit distance across numeric tokens (including decimals like `30.18`) and fraction of number-bearing clips with zero numeric errors, plus per-clip mismatch details.
- **Callsign Accuracy:** Recall of US GA callsigns (`digits + 1–3 NATO phonetic words`, excluding UTC timestamps like `1807 zulu weather`), plus missed callsign details.
- **Avg Latency & Worst Clips:** Mean inference time per clip and the top `--show-errors` (default `10`) highest-WER clips.

**Key Options:**
- `--gold <path>` *(required)*: Audited gold CSV (`*_audited.csv` or a frozen `training/benchmarks/*/gold.csv`).
- `--pred <path>`: Existing prediction CSV to score (omit both `--pred` and `--backend` to score `--gold`'s own primary draft).
- `--backend <name>` & `--model <id>`: Run a backend live over the gold clips. The CrispASR path takes a GGUF model and supports `--hotwords-file` (repeatable), `--beam-size 1` (required for hotwords), and `--post-normalize`.
- `--airport <code>` / `--prompt "<text>"`: Live eval applies the generic US FAA `DEFAULT_PROMPT` (airport code is metadata only — prompts stay airport-agnostic by design); `--prompt` overrides it with custom text.
- `--staging-dir <path>`: Root containing `wavs/` (auto-inferred if omitted).
- `--save-pred <path>` / `--json-out <path>`: Save live predictions CSV and/or JSON report.
- `--show-errors <N>`: Number of worst-WER clips to display (`0` for summary only).

```bash
# 1. Score an existing baseline CSV against a frozen benchmark
uv run atcaption-train eval \
  --gold training/benchmarks/cockpit_e16/gold.csv \
  --pred training/benchmarks/cockpit_e16/baselines/small_en_default.csv

# 2. Score a benchmark's own primary draft column
uv run atcaption-train eval \
  --gold training/benchmarks/liveatc_kpao/gold.csv \
  --show-errors 5

# 3. Product path: score the v7 GGUF with the full hotword stack on frozen KPAO clips
uv run atcaption-train eval --backend crispasr \
  --model releases/model/model-q8_0.gguf \
  --gold training/benchmarks/liveatc_kpao/gold.csv \
  --hotwords-file config/atc_hotwords.txt \
  --hotwords-file config/aircraft_airlines_hotwords.txt \
  --beam-size 1 --transcript-mode clean --post-normalize \
  --save-pred training/benchmarks/liveatc_kpao/baselines/atc_v7_full_stack.csv \
  --json-out training/benchmarks/liveatc_kpao/baselines/atc_v7_full_stack.json
```

For lean inference venvs (e.g. the Cohere 5.x stack), use `training/scripts/run_backend_eval.py`
— the same `evaluate_backend` scoring path with a light import surface.

### Step 8: Train LoRA & Export to CrispASR GGUF (`atcaption-train train`)
Fine-tunes **Cohere Transcribe 2 Nano** (the product base) with FP32 LoRA (`r=64, alpha=128`, attention projections) on Apple Silicon PyTorch MPS with **BatchNorm running-stats frozen**, merges adapters via `merge_and_unload()`, and exports to **CrispASR GGUF `q8_0`** (~481 MB — the Raspberry Pi 5 deployment artifact).

```bash
# Train + held-out eval + GGUF export in one command (uses the .venv-cohere 5.x stack)
.venv-cohere/bin/atcaption-train train \
  --dataset-dir releases/atc_lora_dataset_v7 \
  --base-model CohereLabs/cohere-transcribe-2.0-nano \
  --out-dir models/runs/atc_v7_cohere \
  --epochs 3 --export-gguf --gguf-quantize q8_0
# v7 result: eval_loss 0.6301 (base 1.1388, v6 0.6599).
```

Promote the deployable GGUF to `releases/model/` (provenance + benchmark table in
[`releases/model/README.md`](../releases/model/README.md)). Run provenance (adapter, merged HF,
checkpoints, benchmark logs) stays in `models/runs/atc_v7_cohere/`.

The legacy Whisper-line training path (`openai/whisper-small.en` → `whisper.cpp` `Q5_1`, plus
CT2 export) still lives in `train.py` / `export.py` for reference, but it is **retired as the
product base** — see the Whisper→Cohere decision record in PRD §4.3.1.

---

The `atcaption-train` CLI is a separate distribution (`atcaption-training`) installed
editable into each dev venv — see [Environments](#environments). It imports the shared
`atcaption` package but is never imported by it, so a production install (shared package
only) has no dev-time code and no way to reach it. The production CLI (`atcaption`)
exposes just `transcribe`; everything else here lives behind `atcaption-train`.
