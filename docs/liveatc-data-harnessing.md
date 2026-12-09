# Engineering Doc: LiveATC Training Data Harnessing Pipeline

**Related Documents:** [PRD.md](../PRD.md) | [README.md](../README.md)  
**Target Output:** Audited, leakage-free Hugging Face `AudioFolder` dataset (`releases/atc_lora_dataset_v1/`)  
**Target Model:** `openai/whisper-small.en` LoRA fine-tuning (US FAA general aviation domain)  
**Status:** Implemented (Stages 1–6) / Active PoC  
**Last Updated:** 2026-12-07

---

## 1. Overview & Scope

### Objective
Transform raw, unsegmented audio files downloaded from **LiveATC.net** (`.mp3`) or recorded directly from a cockpit 3.5mm intercom tap (`.wav`/`.mp3`/`.m4a`/`.flac`) into a clean, consistently formatted, human-audited training and evaluation dataset (`1.5–3 hours` of active speech for the Proof of Concept; scalable to `5–10 hours` for cockpit robustness).

### Scope & Non-Goals
- **In Scope:** Archive selection, session-level split assignment, audio decoding and conditioning, neural VAD slicing, aviation-tuned teacher auto-labeling, human-in-the-loop transcript auditing, text normalization, and dataset packaging/validation.
- **Out of Scope:** Software installation/environment setup instructions, LoRA training scripts, adapter merging, and `whisper.cpp` `Q5_1` quantization (covered in downstream training docs).

---

## 2. End-to-End Pipeline Architecture

The pipeline converts long, mostly silent VHF recordings into short, single-transmission audio/text pairs that match how live cockpit audio will be segmented in flight.

```mermaid
flowchart TD
    S1["1. Archive & Audio Sourcing (raw/ Flat MP3s or Cockpit WAVs + Filename Metadata)"]
    S2["2. Audio Decoding & Conditioning (ffmpeg + numpy -> 16 kHz Mono Float)"]
    S3["3. Speech Segmentation & Squelch Gating (Silero VAD ONNX + soundfile -> -1 dBFS PCM16 WAVs)"]
    S4["4. Pluggable Draft Labeling (faster-whisper US-ATC Teacher / Optional Gemini Audio)"]
    S5["5. Human Audit & Normalization (atcaption audit Local Web UI + Deterministic Normalizer)"]
    S6["6. Packaging & QA Gate (atcaption package AudioFolder Verification)"]
    OUT["releases/atc_lora_dataset_v1/ (train/ + test/ + metadata.csv)"]

    S1 -->|"Raw MP3s + Split Manifest"| S2
    S2 -->|"16 kHz Mono Waveform"| S3
    S3 -->|"Single-Transmission WAVs + Staging Manifest"| S4
    S4 -->|"draft_metadata.csv + Confidence Scores"| S5
    S5 -->|"audited_metadata.csv"| S6
    S6 --> OUT
```

### How the Pieces Work Together
1. **LiveATC.net** (or direct cockpit 3.5mm intercom recordings) provides raw audio placed in `raw/`, with self-describing LiveATC filenames (`KPAO2-Twr-Dec-07-2026-1600Z.mp3`) automatically parsed into airport, mount, facility, ISO date, and UTC time so `train` and `test` sessions stay strictly isolated.
2. **`ffmpeg`** decodes LiveATC's low-bitrate `.mp3` streams and multi-channel cockpit `.wav` files into uniform 16 kHz mono float waveforms, while **`numpy` / `soundfile`** normalize each clip's amplitude to `-1 dBFS`.
3. **Silero VAD (ONNX Runtime)** detects actual human speech over VHF static and slices continuous recordings into isolated 1–15 second (configurable up to 30s for ATIS/AWOS) single-transmission `.wav` clips—using the **exact same segmentation parameters** planned for live cockpit inference.
4. **`ct2-transformers-converter`** converts a US-ATC-tuned Hugging Face teacher model (`jeffreysuu/whisper-atc-finetuned`) into CTranslate2 `int8` weights (preserving `tokenizer.json` and `preprocessor_config.json` for 128-mel-bin Large v3 compatibility) so **`faster-whisper`** can generate draft transcripts alongside per-clip confidence signals. A pluggable **`GeminiAudioTranscriber`** adapter shares the same interface for model comparisons (`atcaption compare`).
5. **`atcaption audit`** (a zero-dependency local browser UI) streams each `.wav`, optionally shows a second model's draft side-by-side, sorts by low confidence or model disagreement, and persists human-verified edits atomically to `*_audited.csv` before **`normalize_transcript`** strips timestamps and bracket tags.
6. **`atcaption package`** assembles the final `AudioFolder` structure under `releases/` and enforces hard QA checks (zero session leakage, exact audio/CSV parity, strict 16 kHz mono PCM16 WAV format) before LoRA training begins.

---

## 3. Required Toolchain — What, Why, and Role

| Stage | Tool / Component | Why Chosen | Role in Pipeline |
| :--- | :--- | :--- | :--- |
| **1. Source** | **LiveATC.net Archives** | Authentic US FAA VHF feeds; avoids LDC license (`ATC0`) and EU phraseology bias (`ATCO2` / `UWB-ATCC`) | Supplies raw 30-minute MP3 recordings for target airports & facilities |
| **2. Decode** | **`ffmpeg`** | Handles variable/low-bitrate MP3 headers and channel quirks reliably | Decodes MP3s into uniform mono 16 kHz PCM/float streams |
| **3. Segment** | **Silero VAD (`onnxruntime`)** | Neural speech detector ignores loud VHF static and detects quiet aircraft; matches live cockpit runtime | Splits continuous streams into single-transmission clips and discards clicks/stuck mics |
| **3. Audio I/O** | **`numpy` & `soundfile`** | Fast array math and strict lossless PCM `.wav` serialization | Peak-normalizes clips to `-1 dBFS` and writes 16 kHz mono 16-bit PCM WAVs |
| **4. Convert** | **`ct2-transformers-converter`** | Bridges Hugging Face Transformers checkpoints to CTranslate2 `int8` format | One-time conversion of `jeffreysuu/whisper-atc-finetuned` for fast CPU batch inference |
| **4. Label** | **`faster-whisper`** | High-throughput CTranslate2 Whisper engine with prompt & confidence score support | Runs US-ATC teacher model on each clip to produce `draft_metadata.csv` + log-probs |
| **5. Audit** | **Local Audio/Text Review UI** | Eliminates teacher hallucinations and digit errors before they corrupt LoRA weights | Keyboard-driven replay, inline transcript edit, and approve/reject triage |
| **5–6. QA** | **Text Normalizer + HF `datasets`** | Guarantees uniform Whisper training targets and catches packaging defects early | Standardizes formatting and validates `AudioFolder` loadability & zero leakage |

### Tool Selection Rationale

#### LiveATC.net Archives (Over Public Corpora)
Pure US FAA datasets such as **ATC0 (`LDC94S14A`)** require a paid Linguistic Data Consortium license, while free Hugging Face corpora (`jacktol/ATC-ASR-Dataset` [8,120 rows], which superseded `jacktol/atc-dataset` [14,795 rows]) primarily contain European/ICAO airspace audio (`UWB-ATCC` + `ATCO2`). Downloading local US LiveATC archives gives authentic US FAA cadence, N-number callsigns, and local airport/facility names matching the target cockpit environment.

#### `ffmpeg`
LiveATC archives are compressed low-bitrate `.mp3` streams that occasionally contain non-standard headers, mid-stream bitrate shifts, or stereo-duplicated mono channels. Using `ffmpeg` as the decoding backend prevents silent parser crashes and guarantees clean 16 kHz mono resampling before VAD runs.

#### Silero VAD (ONNX Runtime)
Simple volume/energy squelch fails on VHF radio because open-squelch static can be louder than a distant aircraft transmission. **Silero VAD** is a lightweight (~2 MB) neural model that distinguishes speech formants from white noise:
- Splits a controller clearance and the pilot's readback into separate clips using a tuned `350 ms` silence boundary.
- Filters out brief mic clicks and squelch pops (`< 600 ms`) as well as stuck-mic static bursts (`> 15 s`).
- Prepends `180 ms` of audio padding so the opening syllables of a callsign are never clipped.
- **Training/Inference Parity:** Using the identical Silero VAD model and thresholds during dataset creation ensures the LoRA sees the exact clip boundaries and lead-in padding it will encounter live in the cockpit.

#### `numpy` & `soundfile`
Cockpit and LiveATC transmissions vary widely in volume between a nearby tower transmitter and a weak, high-altitude aircraft. `numpy` scales each isolated clip to a uniform **`-1 dBFS`** peak (`0.89` linear amplitude) without amplifying whole-file static, and `soundfile` writes deterministic **16 kHz, mono, 16-bit PCM `.wav`** files required by Whisper feature extractors.

#### `ct2-transformers-converter` & `faster-whisper` (vs. Gemini Audio)
Generic Whisper models frequently misinterpret FAA phraseology and callsigns (e.g., transcribing `"N532SL"` or `"altimeter 29.92"` as conversational English). Converting an aviation-tuned checkpoint—specifically **`jeffreysuu/whisper-atc-finetuned`** (fine-tuned on US FAA SFO/JFK/IAH LiveATC feeds)—into CTranslate2 `int8` format via `ct2-transformers-converter` (copying `tokenizer.json` and `preprocessor_config.json` so Large v3's `feature_size: 128` mel spectrogram config is preserved) lets **`faster-whisper`** run fast CPU batch inference.

Empirical bake-off testing on audited local clips confirmed `jeffreysuu/whisper-atc-finetuned` as our preferred draft teacher over `gemini-2.5-flash` (`26.7%` vs. `39.6%` WER on 20 KPAO LiveATC clips, and `13.3%` vs. `36.8%` WER for vanilla `small.en` on 28 San Martin cockpit clips). Both backends remain pluggable behind `Transcriber` so frontier audio models can still be evaluated or used for disagreement triage.

#### Local Human Audit Tool (`atcaption audit`) & Deterministic Normalizer
Auto-labeling alone is never sufficient for aviation: any teacher hallucination or transposed altitude/runway digit baked into LoRA weights will reinforce errors in flight. The implemented `atcaption audit` local web UI serves clip audio alongside editable transcripts, optional side-by-side comparison drafts (`--compare-csv`), confidence/disagreement sorting, and keyboard shortcuts (`Approve / Edit / Reject`) with atomic resume on every decision. A deterministic normalizer (`normalize_transcript`) strips timestamp tokens and bracketed tags across all audited labels.

#### Hugging Face `datasets` (`AudioFolder`) Validator
Validating the packaged output directly with Hugging Face's `AudioFolder` loader guarantees that `metadata.csv`, relative `train/` and `test/` paths, UTF-8 encoding, and audio decoding match what the downstream `peft` LoRA trainer expects.

---

## 4. Detailed Stage-by-Stage Data Flow & Contracts

### Stage 1 — Archive Selection & Up-Front Split Assignment
- **Input:** Raw audio files (`.mp3`, `.wav`, `.m4a`, `.flac`) placed in `raw/` (LiveATC archives use self-describing filenames such as `KPAO2-Twr-Dec-07-2026-1600Z.mp3`, removing the need for nested subfolders) or targeted individually via `--input-file`.
- **Speech Density Planning:** Quiet general aviation frequencies can be sparse—in initial KPAO testing, weekday Ground/Tower archives yielded **0.5%–7.0% active speech** (versus **20.7%** on KPBI Ground and **21.6%** on a cockpit intercom recording). Reaching **1.5–3 hours of clean speech** for PoC training requires focusing on busier weekend/peak-hour Bay Area GA Tower/Approach feeds (16+ kbps) and/or multi-hour cockpit recordings.
- **Leakage-Free Split Rule:** Assign each recording to `train` (~85%) or `test` (~15%) **at the archive/date level**. Held-out test audio must come from a **separate recording day or session** so the same controller voice, ATIS code, active runway, and background weather/traffic pattern do not leak between training and evaluation.
- **Output:** Source files are moved out of `raw/` into `processed/` after successful segmentation so `raw/` stays clean as an intake inbox.

### Stage 2 & Stage 3 — Decoding, Silero VAD Slicing & Peak Normalization
- **Input:** Raw `.mp3` files and split metadata.
- **Processing Logic:**
  1. Decode each MP3 via `ffmpeg` to a 16 kHz mono float waveform.
  2. Run Silero VAD (ONNX CPU) with VHF-tuned segmentation parameters:
     - `SAMPLE_RATE = 16000`
     - `VAD_THRESHOLD = 0.45` (catches clipped or weak aircraft transmissions)
     - `MIN_SPEECH_MS = 600` (drops brief squelch clicks/pops)
     - `MIN_SILENCE_MS = 350` (separates controller calls from pilot readbacks)
     - `SPEECH_PAD_MS = 180` (protects initial callsign syllables)
     - `MAX_CLIP_SEC = 15.0` (discards stuck-mic or sustained static bursts)
  3. Discard clips shorter than `1.0 s` (typically isolated `"Roger"` clicks or fragmented noise) and longer than `max_clip_sec` (`15.0 s` default for ATC clearances; configurable up to `30.0 s` when capturing full AWOS/ATIS broadcasts).
  4. Peak-normalize each surviving segment to **`-1 dBFS`** (`clip = (clip / peak) * 0.89` when `peak > 1e-4`) and serialize as 16-bit PCM `.wav`.
- **Output:** `staging/wavs/*.wav` (or `staging/<subset>/wavs/*.wav`) and `segments_manifest.csv` with schema:
  `clip_id, wav_path, source_file, airport, mount, facility, recording_date, utc_time, start_ms, end_ms, duration_sec`

### Stage 4 — Teacher Draft Auto-Labeling
- **Input:** `staging/wavs/*.wav`, `staging/segments_manifest.csv`, and the CTranslate2-converted US-ATC teacher model (`jeffreysuu/whisper-atc-finetuned`, `int8`).
- **Processing Logic:**
  - Transcribe each clip independently via `faster-whisper` with:
    - `language = "en"`, `beam_size = 5`
    - `vad_filter = False` (audio is already VAD-segmented)
    - `condition_on_previous_text = False` (prevents one bad clip from cascading hallucinations into the next clip)
    - **Facility-specific `initial_prompt`** injected per airport/TRACON (e.g., local airport name, tower/approach callsigns, fixes, common runways, sample N-numbers, and standard FAA phrases like `cleared to land`, `hold short`, `altimeter 29.92`).
  - Drop trivial/empty outputs (`len(transcript) < 2`).
  - Capture quality signals (`avg_logprob`, `no_speech_prob`, `compression_ratio`) to guide human triage.
- **Output:** `staging/drafts/<backend>_<model>.csv` adding `backend`, `model_id`, `draft_transcription`, `normalized_transcription`, `avg_logprob`, `no_speech_prob`, `compression_ratio`, `latency_sec`, and `audit_status = pending`.

### Stage 5 — Human-in-the-Loop Audit & Text Normalization
- **Input:** `staging/draft_metadata.csv` + `staging/wavs/*.wav`.
- **Audit Triage Strategy:**
  - **`test/` Split (Mandatory 100% Audit):** Every clip in the 15% held-out test set **must** be manually heard and verified so PoC Go/No-Go metrics (`>85%` callsign accuracy, `0` digit transpositions) measure ground truth rather than teacher bias.
  - **`train/` Split (Prioritized Audit):** Review lowest `avg_logprob` and high `compression_ratio` clips first (highest likelihood of hallucinations), followed by clips containing digits, frequencies, or N-numbers.
- **Reviewer Actions:**
  - **Approve:** Audio is clear single transmission and transcript matches verbatim.
  - **Edit:** Correct misheard callsigns, digits, fixes, or clipped words.
  - **Reject:** Drop unintelligible, heavily stepped-on (heterodyned), or mid-word truncated clips.
- **Deterministic Post-Audit Normalization:** Automatically strip non-speech bracket tags (e.g., `[static]`), collapse extra whitespace, enforce numeric digit formatting, and verify zero timestamp tokens.
- **Output:** `staging/drafts/<name>_audited.csv` preserving original draft columns alongside `audit_status` (`approved` / `edited` / `reject` / `pending`) and `final_transcription`.

### Stage 6 — Leakage-Free Packaging, Benchmark Promotion & Automated QA Gate
- **Training Data (`atcaption package`):** Copies approved `staging/` WAVs into session-isolated `train/` and `test/` folders (`releases/atc_lora_dataset_v1/`), writes canonical UTF-8 `metadata.csv`, and enforces hard QA checks:
  1. **Zero Leakage:** Zero overlap in `source_file` or `recording_date` between `train/` and `test/`.
  2. **Split Ratio:** `test/` represents ~15% of total speech duration / clip count.
  3. **CSV & File Parity:** Every `file_name` in `metadata.csv` exists on disk, and no orphan `.wav` files exist.
  4. **Audio Compliance:** Every file is readable 16 kHz, mono, 16-bit PCM `.wav` within `1.0–15.0 s` and non-silent.
  5. **Text Compliance:** No empty strings, no bracketed tags (`[...]`), and no Whisper timestamp tokens.
  6. **Loader Check:** Successfully loads via Hugging Face `datasets` `AudioFolder` builder without errors.
- **Held-Out Evaluation Suites (`atcaption benchmark`):** Promotes 100% human-audited evaluation sessions out of `staging/` into self-contained `benchmarks/<name>/` directories (`gold.csv`, `wavs/`, `baselines/`) so frozen eval benchmarks are physically separated from training data.

---

## 5. Transcription & Audit Rubric (Data Quality Standards)

| Rule | Standard to Enforce | Example (Good vs. Bad) |
| :--- | :--- | :--- |
| **Single Transmission Only** | One PTT key-up per clip (2–8s typical); never merge multi-turn exchanges | Good: `"Cessna 532SL, Palo Alto Tower, runway 31, cleared to land."` / Bad: Controller clearance + pilot readback in one clip |
| **Standardized Digits** | Always write numbers, runways, altitudes, frequencies, and altimeters as digits | Good: `"wind 270 at 10, altimeter 29.92, runway 31, squawk 1200"` / Bad: `"two seven zero at ten, two niner niner two"` |
| **Consistent Callsigns & Spoken Phonetics** | Transcribe spoken phonetic words verbatim (`"Alpha November"`) rather than forcing abbreviations (`"AN"`), and apply one aircraft/callsign convention uniformly | Good: `"San Martin traffic, 213 Alpha November, turning right base, 32"` / Avoid mixing `"213AN"` and `"213 Alpha November"` |
| **No Timestamps** | Omit timestamps; Whisper trains with `<\|notimestamps\|>` by default | Plain text sentence only |
| **No Bracket Tags** | Remove all `[static]`, `[inaudible]`, `[click]`, or speaker tags | Strip tags completely; reject clip if speech itself is unintelligible |
| **Keep vs. Drop Policy** | Keep moderately noisy but intelligible VHF speech (builds cockpit robustness); drop stepped-on carriers, pure static, or clipped partial words | Drop: `"...cleared for..."` cut off mid-clearance; Keep: noisy but complete transmission |

---

## 6. Workspace Artifact Organization & Downstream Handoff

Keep raw audio, cached teacher models, intermediate staging artifacts, and packaged training releases strictly separated so any stage can be re-run without re-downloading or losing manual audit work:

```text
atcaption/
├── PRD.md                                  # Product requirements & milestone roadmap
├── README.md                               # Quickstart & runnable CLI training-data guide
├── pyproject.toml                          # Python 3.11 package & dependency manifest
├── docs/
│   └── liveatc-data-harnessing.md          # This engineering design document
├── src/atcaption/                          # Pipeline package
│   ├── cli.py                              # CLI: segment, transcribe, compare, audit, benchmark, eval, train, export, package
│   ├── metadata.py                         # LiveATC filename parser & airport prompts
│   ├── segmenter.py                        # ffmpeg decode + Silero VAD + -1 dBFS WAV writer
│   ├── normalize.py                        # Deterministic transcript cleanup
│   ├── audit.py                            # Local web audio/transcript review server
│   ├── eval.py                             # Aviation WER/digit/callsign eval & benchmark promotion
│   ├── train.py                            # Apple Silicon MPS FP32 LoRA training & merging
│   ├── export.py                           # Merged HF -> GGML / Q5_1 / CT2 exporter
│   ├── packager.py                         # Session-isolated AudioFolder packager & QA gate
│   └── transcribers/
│       ├── base.py                         # Pluggable Transcriber ABC & TranscriptResult
│       ├── faster_whisper_backend.py       # HF -> CT2 converter + faster-whisper engine
│       ├── gemini_backend.py               # Optional Gemini multimodal audio adapter
│       └── whisper_cpp_backend.py          # Local whisper-cli backend for GGML .bin verification
├── raw/                                    # Incoming LiveATC MP3s & cockpit recordings (gitignored)
├── processed/                              # Processed raw files moved out of raw/ after segmentation (gitignored)
├── models/                                 # Cached CT2 int8 teacher weights & LoRA runs (gitignored)
├── staging/                                # Training workspace: manifests, WAVs, drafts & audits (gitignored)
│   ├── wavs/
│   ├── segments_manifest.csv               # Currently holds KPBI training clips
│   ├── drafts/
│   └── flying_salesman_imc/                # Segmented IMC cockpit flight clips ready for audit
│       ├── wavs/
│       ├── segments_manifest.csv
│       └── drafts/
│           └── jeffreysuu_imc.csv
├── benchmarks/                             # Frozen held-out gold eval sets, never used for training (gitignored)
│   ├── cockpit_e16/                        # 28 San Martin cockpit clips (gold.csv + wavs/ + baselines/)
│   └── liveatc_kpao/                       # 20 Dec 7 KPAO LiveATC clips (gold.csv + wavs/ + baselines/)
└── releases/                               # Final QA-passed Hugging Face AudioFolder outputs (gitignored)
    └── atc_lora_dataset_v1/
        ├── metadata.csv                    # UTF-8: file_name,transcription
        ├── train/
        └── test/
```

### Contract Handed Off to LoRA Training
The downstream MacBook M5 (`peft` + PyTorch MPS) training stage consumes `releases/atc_lora_dataset_v1/` directly via Hugging Face `AudioFolder` and relies on three guarantees:
1. Every `.wav` is 16 kHz, mono, 16-bit PCM, peak-normalized to `-1 dBFS`, and represents a single radio transmission (`1.0–15.0 s`).
2. Every `transcription` is normalized plain text with consistent digits and zero timestamps or bracket tags.
3. The `test/` split is 100% human-audited and session-isolated, providing a trustworthy benchmark for the PoC Go/No-Go gate (`>85%` callsign accuracy, zero digit transpositions, zero silence hallucinations).
