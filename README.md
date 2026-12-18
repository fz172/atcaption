# ATCaption

Offline cockpit ATC radio transcriber — training data harnessing pipeline, model training/eval, and product inference stack.

**Current product model:** Cohere Transcribe 2 Nano LoRA (**`v9`**, 1,425 train clips / 93.0 min, license-clean) on the **CrispASR** runtime (GGUF `q8_0`, 481 MB) with inference-time hotword biasing + extensible plugin post-normalization (including airport runway repair). Decision record: PRD §4.3.1 & [releases/model/README.md](releases/model/README.md).

**Project Docs:** [PRD.md](PRD.md) | [LiveATC Data Harnessing Eng Doc](docs/liveatc-data-harnessing.md) | [Pi Frontend Requirements](frontend/REQUIREMENTS.md)

---

## Repository Structure

```text
atcaption/
├── PRD.md                                  # Product requirements, hardware BOM & roadmap
├── README.md                               # Setup, data workflow & product inference instructions
├── dev.sh                                  # Full-stack dev launcher (§11.3): daemon file-replay + Flutter UI, one command
├── pyproject.toml                          # Python 3.11 package & dependency manifest
├── docs/
│   └── liveatc-data-harnessing.md          # Data pipeline architecture & QA design doc
├── src/atcaption/                          # SHARED library — installable package used by training AND production
│   ├── cli.py                              # Production CLI (`atcaption`): transcribe (CrispASR) only
│   ├── manifest_jobs.py                    # Shared manifest -> draft-CSV batch runner (used by both CLIs)
│   ├── metadata.py                         # LiveATC filename parser, radio prompt & draft-CSV schema
│   ├── normalize.py                        # Timestamp/bracket cleanup + ATC spoken-number harmonization
│   ├── postprocess/                        # Pure-stdlib extensible post-processing plugin pipeline + runway repair
│   ├── airports.py                         # Airport index + runway inventory lookup (hotword overlays)
│   ├── wer.py                              # Frozen aviation WER scoring path (shared with regressions)
│   └── transcribers/
│       ├── base.py                         # Pluggable Transcriber ABC & TranscriptResult
│       ├── degeneration.py                 # Repetition-loop guard (default-on for CrispASR)
│       └── crispasr_backend.py             # CrispASR GGUF CLI backend (product path; hotwords + guard)
├── training/                               # TRAINING-ONLY distribution `atcaption-training` (dev-time; see training/README.md)
│   ├── pyproject.toml                      # Second installable package; console script `atcaption-train`
│   ├── cli.py                              # Dev CLI (`atcaption-train`): segment/fetch-adsb/transcribe/captions/compare/package/audit/eval/train/export/benchmark
│   ├── __main__.py                         # `python -m training` alternative entry point
│   ├── adsb.py                             # Historical ADS-B trace fetcher (adsblol) + filtering
│   ├── draft_pipeline.py                   # Latest-release CrispASR draft pipeline (hotwords, ADS-B, PP)
│   ├── train.py                            # Apple Silicon MPS FP32 LoRA training & merging (Whisper + Cohere)
│   ├── export.py                           # Merged HF -> GGML/Q5_1/CT2 (Whisper) or CrispASR GGUF (Cohere)
│   ├── packager.py                         # Session-isolated Hugging Face AudioFolder packager
│   ├── segmenter.py                        # ffmpeg decode + Silero VAD + -1 dBFS WAV writer
│   ├── captions.py                         # YouTube auto-caption normalization & clip mapping
│   ├── eval.py                             # Aviation WER, number accuracy & callsign evaluator
│   ├── audit.py                            # Local browser audio/transcript audit server
│   ├── transcribers/                       # Teacher/eval backends (faster-whisper, whisper.cpp, Moonshine, Gemini, Cohere-HF)
│   ├── scripts/
│   │   ├── fetch_adsb.py                   # Historical ADS-B trace fetcher for training CLI/scripts
│   │   ├── run_backend_eval.py             # Standalone eval runner for lean inference venvs
│   │   ├── rescore_pred.py                 # Re-score a pred CSV raw (frozen) or ATC-harmonized
│   │   ├── compare_benchmarks.py           # Markdown comparison table across baseline JSONs
│   │   ├── smoke_cohere_lora.py            # LoRA mechanics smoke test (train/merge/parity)
│   │   └── convert-cohere-asr-v2-to-gguf.py # Upstream CrispASR HF -> GGUF converter (export path)
│   ├── raw/                                # Incoming raw .mp3 / .wav / .webm files (gitignored)
│   ├── processed/                          # Archive of raw files after segmentation (gitignored)
│   ├── staging/                            # Training-data workspace: segmented WAVs, manifests, drafts & audits (gitignored)
│   └── benchmarks/                         # Frozen held-out gold eval suites, never used for training (gitignored)
        ├── cockpit_e16/                    # 28 San Martin cockpit 3.5mm clips (gold.csv + wavs/ + baselines/)
        └── liveatc_kpao/                   # 20 Dec 7 KPAO LiveATC clips (gold.csv + wavs/ + baselines/)
├── deploy/
│   └── version.py                          # VERSION manifest generator (git sha, model version, checksums)
├── frontend/                               # PRODUCTION Raspberry Pi pipeline (see frontend/README.md & frontend/REQUIREMENTS.md)
│   ├── REQUIREMENTS.md                     # Pi frontend architecture, IPC & implementation task list
│   ├── ipc/contract.json                   # Single-source-of-truth Unix-socket IPC wire contract
│   ├── daemon/                             # Dependency-light cockpit daemon (`atcaption-daemon`, `atcaption-harness`)
│   ├── app/                                # Flutter cockpit kiosk app (`flutter-pi` target)
│   ├── fixtures/                           # Post-install smoke-test fixture WAV + manifest (§12.1/§12.2)
│   ├── ui/sample_code.dart                 # Visual design mock
│   └── tools/
│       ├── find_airports.py                # Airports near a lat/lon -> hotword overlay file
│       └── build_airport_index.py          # Build config/airport_coords.csv from OurAirports (public domain)
├── config/                                 # Shared hotword configuration (used by eval AND production)
│   ├── atc_hotwords.txt                    # Generic FAA/CTAF hotword vocabulary
│   ├── aircraft_airlines_hotwords.txt      # Aircraft types + airline callsigns (no location leakage)
│   ├── airport_coords.csv                  # US airport -> lat/lon index (generated)
│   └── airport_runways.csv                 # US airport runway inventory (~19.9k airports, post-process plugin)
├── models/                                 # CrispASR binary, cached teacher weights, LoRA run provenance (gitignored)
└── releases/                               # Release artifacts (gitignored except releases/model/README.md)
    ├── model/                              # FINAL deployable model: v9 q8_0 GGUF (+ f16, train summary, README)
    └── atc_lora_dataset_v9/                # Current license-clean dataset release (v8_all archived in releases/atc_lora_dataset_v8_all/)
```

### Production vs. training split
- **`src/atcaption/`** is the **shared** installable package: everything both the training pipeline and the
  production frontend need (transcript normalization, airport index, the CrispASR backend + degeneration
  guard, the batch transcription runner). Its CLI (`atcaption`) exposes production inference only
  (`transcribe --backend crispasr`). A production deploy ships only this + `config/` + `releases/model/`.
- **`training/`** is a **separate installable distribution** (`atcaption-training`, dev-time only): LoRA
  training, export, dataset packaging, teacher backends, eval/audit, and its own CLI (`atcaption-train`).
  The dependency runs **one way only** — `atcaption-train` imports the shared `atcaption` package; the
  shared package never imports `training/`. Install it editable into each dev venv (see below).
- **`frontend/`** is the Raspberry Pi production pipeline (`frontend/daemon/`, `frontend/app/`, `frontend/ipc/`; see [frontend/README.md](frontend/README.md) and [frontend/REQUIREMENTS.md](frontend/REQUIREMENTS.md)).
- **`releases/model/`** holds the final deployable GGUF that production consumes.

### Training vs. Eval Separation
- **`training/staging/`** is strictly for **training data** being prepared, transcribed, and audited.
- **`training/benchmarks/`** holds **frozen, 100% human-audited held-out evaluation sets** (`gold.csv` + `wavs/` + `baselines/`). Once an audited session is promoted into `training/benchmarks/` via `atcaption-train benchmark`, remove that session's clips from `training/staging/` and never pass `training/benchmarks/` into `--train-csv`.

---

## Prerequisites & Setup

- **macOS** (Apple Silicon) with **`ffmpeg`** and **`uv`** installed (`ffmpeg` is used to decode `.mp3`/`.wav` audio streams to 16 kHz mono).
- **Python 3.11** (managed automatically by `uv`).

Two environments, because the Whisper teacher stack and the Cohere product stack need incompatible `transformers` major versions (core pin is `>=4.45,<5`). The root workspace ([pyproject.toml](pyproject.toml)) has three members (`atcaption`, `training/` → `atcaption-training`, and `frontend/daemon/` → `atcaption-daemon`); `.venv` installs all three, while `.venv-cohere` gets the shared `atcaption` runtime and `atcaption-training`:

```bash
# .venv — main pipeline + daemon (Silero VAD, faster-whisper teacher, audit UI, packager, cockpit daemon; transformers 4.x).
# --all-packages installs all workspace packages (shared runtime, training CLI, and cockpit daemon).
uv sync --python 3.11 --all-packages

# .venv-cohere — Cohere product stack (transformers 5.x): LoRA training + CrispASR/cohere eval.
# Installed manually (the <5 pin would conflict): shared package editable without deps,
# then the 5.x stack, then the training CLI (--no-deps keeps the pinned stack intact).
uv venv .venv-cohere --python 3.11
uv pip install -p .venv-cohere/bin/python -e . --no-deps
uv pip install -p .venv-cohere/bin/python \
  "transformers>=5,<6" torch peft accelerate soundfile numpy safetensors huggingface-hub
uv pip install -p .venv-cohere/bin/python -e training/ --no-deps

# Optional extras (main venv)
uv sync --python 3.11 --all-packages --extra gemini      # Gemini multimodal backend (export GEMINI_API_KEY)
uv sync --python 3.11 --all-packages --extra packaging   # HF datasets for AudioFolder validation

# CrispASR runtime binary (product STT engine; vendored at models/crispasr/, gitignored).
# The CrispASR backend itself is stdlib-only — this binary is its only requirement.
mkdir -p models/crispasr
curl -L -o /tmp/crispasr.tar.gz https://github.com/CrispStrobe/CrispASR/releases/download/v0.8.58/crispasr-macos-arm64.tar.gz
tar xzf /tmp/crispasr.tar.gz -C models/crispasr   # -> models/crispasr/crispasr (repo-convention path)

# Verify
uv run atcaption --help          # production CLI: transcribe (crispasr) only
uv run atcaption-train --help    # dev pipeline CLI: segment/transcribe/eval/train/...
.venv-cohere/bin/atcaption-train --help
```

---

## Training & Model Workflow (dev-time)

The entire dataset-preparation workflow — segmentation, draft labeling, human audit,
benchmark freezing, evaluation, and LoRA training/export — now lives in
[training/README.md](training/README.md), driven by the **`atcaption-train`** CLI
(separate `atcaption-training` distribution; the shared `atcaption` CLI never imports
it). The working-data layout (`training/raw/`, `training/processed/`,
`training/staging/`, `training/benchmarks/`) is documented there too. Everything
there is dev-only: none of it ships to the Pi.

---

## Product Inference (`v9` Cohere + hotwords + plugin post-process)

The production STT path runs the **`v9`** GGUF on the **CrispASR** runtime with inference-time
hotword biasing and extensible plugin post-normalization (including airport runway repair). This is the stack the Raspberry Pi
daemon (`frontend/daemon/`) drives via `crispasr --server`; on the desktop it can also be exercised
in batch mode through `atcaption transcribe` (or `atcaption-train eval --backend crispasr`).

**Batch CLI runs use three vocabulary files** (repeatable `--hotwords-file`; the backend
concatenates them, stripping `#` comment lines — the runtime would otherwise bias on them), while the Pi daemon adds layer 4 (**ownship callsign**) to a **4-layer decoder hotword stack**; GDL 90 traffic callsigns (Stratux `gen_gdl90`, P4.5) deliberately stay **out** of the trie (§8 trie discipline — dynamic tails regressed non-callsign tokens) and feed post-processing via `PostProcessContext.nearby_callsigns` instead. Static lists are generic — no benchmark leakage — so evals stay comparable:

| File | Contents | Location-specific? |
| :--- | :--- | :--- |
| `config/atc_hotwords.txt` | Generic FAA/CTAF phraseology + ICAO phonetic alphabet | No |
| `config/aircraft_airlines_hotwords.txt` | Aircraft types + US airline radio callsigns | No |
| airport overlay (generated) | K nearest airports → spoken names, from GPS position | **Yes** |

```bash
# 1. Generate a location-aware airport overlay from a GPS position (production tool)
.venv/bin/python frontend/tools/find_airports.py \
  --lat 37.43 --lon -122.10 --radius-km 30 \
  --hotwords-out /tmp/airports_overlay.txt

# 2. Transcribe with the full product stack (greedy decode is required for hotwords)
uv run atcaption transcribe --backend crispasr \
  --model releases/model/model-q8_0.gguf \
  --hotwords-file config/atc_hotwords.txt \
  --hotwords-file config/aircraft_airlines_hotwords.txt \
  --hotwords-file /tmp/airports_overlay.txt \
  --beam-size 1 --post-normalize \
  --manifest training/staging/segments_manifest.csv
```

Notes:
- **Hotwords are case-sensitive** — proper nouns must be Title Case (`San Martin`, not `san martin`).
  Per-phrase boost is optional (`Name^4.0`; default 2.0).
- The **degeneration guard** (repetition-loop truncation) is on by default for CrispASR; it surfaces
  as `TranscriptResult.degeneration_truncated`.
- `--post-normalize` applies the idempotent ATC post-processing plugin pipeline (digits, AWOS dew point, runway validation via `config/airport_runways.csv`).
- Benchmark hygiene: passing a *benchmark airport's own* location puts that name in the overlay, so
  airport-conditioned runs are tagged separately (`hwloc`/`hwairloc`) from frozen generic-vocab baselines.

---

## Current Baseline Benchmarks (`v9` product model)

Frozen held-out suites: **KPAO** (20 LiveATC tower/ground clips) and **E16** (28 San Martin cockpit
intercom clips). Product config = `v9` `q8_0` + generic/aircraft hotwords + clean mode + post-normalize; full per-clip provenance (incl. the `v8_all` comparison and the ADS-B-assisted variants) is in [releases/model/README.md](releases/model/README.md) (earlier `v7` baseline: KPAO 33.6% raw / E16 12.0% generic-only, 10.6% with location overlay — plus Whisper/zero-shot references in PRD §4.3.1).

| Benchmark | WER (raw / ATC-norm) | Callsign Accuracy | Number Error Rate | Latency (Metal) |
| :--- | :---: | :---: | :---: | :---: |
| KPAO (LiveATC tower/ground) | **31.5%** / **30.6%** | 50.0% | 39.5% | ~0.14 s/clip |
| E16 (San Martin cockpit) | **5.3%** / **5.0%** | 94.4% | 6.1% | ~0.12 s/clip |

Historical Whisper-line references (retired as product base): the best in-house Whisper LoRA
plateaued at KPAO 42.9% / E16 27.6%, and the `jeffreysuu` teacher reached 35.7% / 18.1% but at
~6–7 s/clip. Historical PoC exit-criteria notes are tracked in PRD §5.

## Next Milestones (In Progress)
1. **Raspberry Pi 5 Frontend (`frontend/`)** — P0–P3 are complete: the cockpit daemon (`frontend/daemon/`, 470 tests green), IPC contract (`frontend/ipc/contract.json`), test harness + regression suite (`atcaption-harness`), environment self-check (`atcaption doctor`), full-stack dev launcher (`./dev.sh`), smoke fixture (`frontend/fixtures/`), and Flutter kiosk UI (`frontend/app/`, 83 tests green, `pi5-64` ARM64 cross-build verified) are built. **P4** (Mac full-stack integration, Stratux `gen_gdl90` GDL 90 UDP:4000 sensor path + traffic-callsign post-processing context, live sensor-edge state push, production CLI/loader readiness) is 13/14 done — remaining: the `P4.9` release-train switchback (blocked on the official CrispASR `v0.8.61+` binaries). **P5** (Pi packaging, bare-SD-card scope) has its tooling built + dev-verified on 2026-12-17 — `deploy/package.sh` (staging artifact), `deploy/install.sh` (one-command installer with doctor + smoke gate), `deploy/push.sh` (field updates), operator manual `deploy/README.md`, plan `packaging_plan.md` — pending the first Pi hardware run, then **P6** (tethered 5" HDMI display + internal Stratux `gen_gdl90` hardware bring-up & ground tests to verify ~2–4 s per 5 s clip).
2. **Training Data Expansion** — Grow from the current **93.0 min (`v9`)** toward the 5–10 h sweet spot
   with real in-flight headset-tap audio (keep every release license-clean / LDC-free).
3. **Quality Push on KPAO** — KPAO tower/ground number talk is the top remaining error cluster
   (num-err 45.5%, callsigns 45.5%); targeted data + hotword + GDL 90 live-traffic work is the highest-value next step.
