# Engineering Doc: LiveATC Training Data Harnessing Pipeline

**Related Documents:** [PRD.md](../PRD.md) | [README.md](../README.md)  
**Target Output:** Audited, leakage-free Hugging Face `AudioFolder` dataset (`releases/atc_lora_dataset_v7/` — current license-clean release)  
**Target Model:** LoRA fine-tuning of `CohereLabs/cohere-transcribe-2.0-nano` (product path, via CrispASR GGUF) — `openai/whisper-small.en` line (v1–v4) retired as product base but `jeffreysuu/whisper-atc-finetuned` remains the auto-labeling teacher; family auto-detected from the base checkpoint (PRD §4.3.1)  
**Status:** Implemented (Stages 1–6) / Desktop PoC Complete  
**Last Updated:** 2026-12-12

---

## 1. Overview & Scope

### Objective
Transform raw, unsegmented audio files downloaded from **LiveATC.net** (`.mp3`) or recorded directly from a cockpit 3.5mm intercom tap (`.wav`/`.mp3`/`.m4a`/`.flac`) into a clean, consistently formatted, human-audited training and evaluation dataset (`1.5–3 hours` of active speech for the Proof of Concept; scalable to `5–10 hours` for cockpit robustness).

### Scope & Non-Goals
- **In Scope:** Archive selection, session-level split assignment, audio decoding and conditioning, neural VAD slicing, aviation-tuned teacher auto-labeling, human-in-the-loop transcript auditing, text normalization, and dataset packaging/validation.
- **Out of Scope:** Software installation/environment setup instructions, LoRA training scripts, adapter merging, and CrispASR GGUF `q8_0` quantization (covered in the PRD §4.3 and the training docs).

---

## 2. End-to-End Pipeline Architecture

The pipeline converts long, mostly silent VHF recordings into short, single-transmission audio/text pairs for LoRA fine-tuning and held-out evaluation.

```mermaid
flowchart TD
    S1["1. Archive & Audio Sourcing (training/raw/ Flat MP3s or Cockpit WAVs + Filename Metadata)"]
    S2["2. Audio Decoding & Conditioning (ffmpeg + numpy -> 16 kHz Mono Float)"]
    S3["3. Speech Segmentation & Squelch Gating (Silero VAD ONNX + soundfile -> -1 dBFS PCM16 WAVs)"]
    S4["4. Pluggable Draft Labeling (faster-whisper US-ATC Teacher / Optional Gemini Audio)"]
    S5["5. Human Audit & Normalization (atcaption-train audit Local Web UI + Deterministic Normalizer)"]
    S6["6. Packaging & QA Gate (atcaption-train package AudioFolder Verification)"]
    OUT["releases/atc_lora_dataset_v7/ (train/ + test/ + metadata.csv)"]

    S1 -->|"Raw MP3s + Split Manifest"| S2
    S2 -->|"16 kHz Mono Waveform"| S3
    S3 -->|"Single-Transmission WAVs + Staging Manifest"| S4
    S4 -->|"drafts/*.csv + Confidence Scores"| S5
    S5 -->|"audited_metadata.csv"| S6
    S6 --> OUT
```

### How the Pieces Work Together
1. **LiveATC.net** (or direct cockpit 3.5mm intercom recordings) provides raw audio placed in `training/raw/`, with self-describing LiveATC filenames (`KPAO2-Twr-Dec-07-2026-1600Z.mp3`) automatically parsed into airport, mount, facility, ISO date, and UTC time so `train` and `test` sessions stay strictly isolated.
2. **`ffmpeg`** decodes LiveATC's low-bitrate `.mp3` streams and multi-channel cockpit `.wav` files into uniform 16 kHz mono float waveforms, while **`numpy` / `soundfile`** normalize each clip's amplitude to `-1 dBFS`.
3. **Silero VAD (ONNX Runtime)** detects actual human speech over VHF static and slices continuous recordings into isolated 1–15 second (configurable up to 30s for ATIS/AWOS) single-transmission `.wav` clips. **Note:** Silero VAD is a *dataset-creation* tool only — the inference runtime (CrispASR + Cohere) segments audio internally; placing VAD in front of the product transcriber was measured to worsen WER and halve speed, so there is no training/inference segmentation-parity requirement (an earlier design assumption, now retired).
4. **`ct2-transformers-converter`** converts a US-ATC-tuned Hugging Face teacher model (`jeffreysuu/whisper-atc-finetuned`) into CTranslate2 `int8` weights (preserving `tokenizer.json` and `preprocessor_config.json` for 128-mel-bin Large v3 compatibility) so **`faster-whisper`** can generate draft transcripts alongside per-clip confidence signals. A pluggable **`GeminiAudioTranscriber`** adapter shares the same interface for model comparisons (`atcaption-train compare`).
5. **`atcaption-train audit`** (a zero-dependency local browser UI) streams each `.wav`, optionally shows a second model's draft side-by-side, sorts by low confidence or model disagreement, and persists human-verified edits atomically to `*_audited.csv` before **`normalize_transcript`** strips timestamps and bracket tags.
6. **`atcaption-train package`** assembles the final `AudioFolder` structure under `releases/` and enforces hard QA checks (zero session leakage, exact audio/CSV parity, strict 16 kHz mono PCM16 WAV format) before LoRA training begins.

---

## 3. Required Toolchain — What, Why, and Role

| Stage | Tool / Component | Why Chosen | Role in Pipeline |
| :--- | :--- | :--- | :--- |
| **1. Source** | **LiveATC.net Archives** | Authentic US FAA VHF feeds; avoids LDC license (`ATC0`) and EU phraseology bias (`ATCO2` / `UWB-ATCC`) | Supplies raw 30-minute MP3 recordings for target airports & facilities |
| **2. Decode** | **`ffmpeg`** | Handles variable/low-bitrate MP3 headers and channel quirks reliably | Decodes MP3s into uniform mono 16 kHz PCM/float streams |
| **3. Segment** | **Silero VAD (`onnxruntime`)** | Neural speech detector ignores loud VHF static and detects quiet aircraft (dataset-creation only) | Splits continuous streams into single-transmission clips and discards clicks/stuck mics |
| **3. Audio I/O** | **`numpy` & `soundfile`** | Fast array math and strict lossless PCM `.wav` serialization | Peak-normalizes clips to `-1 dBFS` and writes 16 kHz mono 16-bit PCM WAVs |
| **4. Convert** | **`ct2-transformers-converter`** | Bridges Hugging Face Transformers checkpoints to CTranslate2 `int8` format | One-time conversion of `jeffreysuu/whisper-atc-finetuned` for fast CPU batch inference |
| **4. Label** | **`faster-whisper`** | High-throughput CTranslate2 Whisper engine with prompt & confidence score support | Runs US-ATC teacher model on each clip to produce `drafts/<backend>_<model>.csv` + log-probs |
| **5. Audit** | **Local Audio/Text Review UI** | Eliminates teacher hallucinations and digit errors before they corrupt LoRA weights | Keyboard-driven replay, inline transcript edit, and approve/reject triage |
| **5–6. QA** | **Text Normalizer + HF `datasets`** | Guarantees uniform training targets (Whisper teacher line + Cohere product line) and catches packaging defects early | Standardizes formatting and validates `AudioFolder` loadability & zero leakage |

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
- **Training-data role only:** VAD shapes the clip boundaries and lead-in padding the LoRA sees during training. The product runtime does **not** run VAD in front of the transcriber (measured: worsens WER, halves speed — CrispASR chunks long audio itself), so clip-boundary parity between training and inference is not required.

#### `numpy` & `soundfile`
Cockpit and LiveATC transmissions vary widely in volume between a nearby tower transmitter and a weak, high-altitude aircraft. `numpy` scales each isolated clip to a uniform **`-1 dBFS`** peak (`0.89` linear amplitude) without amplifying whole-file static, and `soundfile` writes deterministic **16 kHz, mono, 16-bit PCM `.wav`** files required by Whisper feature extractors.

#### `ct2-transformers-converter` & `faster-whisper` (vs. Gemini Audio)
Generic Whisper models frequently misinterpret FAA phraseology and callsigns (e.g., transcribing `"N532SL"` or `"altimeter 29.92"` as conversational English). Converting an aviation-tuned checkpoint—specifically **`jeffreysuu/whisper-atc-finetuned`** (fine-tuned on US FAA SFO/JFK/IAH LiveATC feeds)—into CTranslate2 `int8` format via `ct2-transformers-converter` (copying `tokenizer.json` and `preprocessor_config.json` so Large v3's `feature_size: 128` mel spectrogram config is preserved) lets **`faster-whisper`** run fast CPU batch inference.

Empirical bake-off testing on audited local clips confirmed `jeffreysuu/whisper-atc-finetuned` as our preferred draft teacher over `gemini-2.5-flash` (`26.7%` vs. `39.6%` WER on 20 KPAO LiveATC clips, and `13.3%` vs. `36.8%` WER for vanilla `small.en` on 28 San Martin cockpit clips). Both backends remain pluggable behind `Transcriber` so frontier audio models can still be evaluated or used for disagreement triage.

#### Local Human Audit Tool (`atcaption-train audit`) & Deterministic Normalizer
Auto-labeling alone is never sufficient for aviation: any teacher hallucination or transposed altitude/runway digit baked into LoRA weights will reinforce errors in flight. The implemented `atcaption-train audit` local web UI serves clip audio alongside editable transcripts, optional side-by-side comparison drafts (`--compare-csv`), confidence/disagreement sorting, and keyboard shortcuts (`Approve / Edit / Reject`) with atomic resume on every decision. A deterministic normalizer (`normalize_transcript`) strips timestamp tokens and bracketed tags across all audited labels.

#### Hugging Face `datasets` (`AudioFolder`) Validator
Validating the packaged output directly with Hugging Face's `AudioFolder` loader guarantees that `metadata.csv`, relative `train/` and `test/` paths, UTF-8 encoding, and audio decoding match what the downstream `peft` LoRA trainer expects.

#### Product STT: Cohere Transcribe 2 + CrispASR (vs. the Whisper line)
The dataset pipeline is model-agnostic, but the **product** STT path moved from `whisper-small.en` LoRA (releases v1–v4, `whisper.cpp` `Q5_1`) to **Cohere Transcribe 2 Nano LoRA** (releases v5+; v7 = license-clean) running on the **CrispASR** ggml runtime. Measured drivers (full decision record + benchmark table in PRD §4.3.1):
- **Quality:** best Whisper LoRA plateaued at 42.9% / 27.6% WER (KPAO / E16); fine-tuned Cohere v7 + hotword stack reaches **33.6% / 10.6%**, beating even the slow Whisper teacher (35.7% / 18.1% at ~6–7 s/clip).
- **Speed:** CrispASR greedy inference ~0.12–0.14 s/clip on Apple Silicon Metal — ~12× faster than whisper-small.en; the 481 MB `q8_0` GGUF + ~0.7 GB RSS keeps the Pi 5 CPU path viable (Linux ARM64 builds exist).
- **Capability:** CrispASR's inference-time Aho-Corasick **hotword biasing** (this repo's `config/*.txt` vocabulary stack + GPS airport overlays) has no Whisper equivalent — `initial_prompt` offers no token-level bias. Hotwords are what closed the airport/aircraft-name error gap without retraining.
- The Whisper line remains in use where it still wins: the `jeffreysuu` teacher auto-labels training drafts (Stage 4) and serves as a frozen reference baseline.

---

## 4. Detailed Stage-by-Stage Data Flow & Contracts

### Stage 1 — Archive Selection & Up-Front Split Assignment
- **Input:** Raw audio files (`.mp3`, `.wav`, `.m4a`, `.flac`) placed in `training/raw/` (LiveATC archives use self-describing filenames such as `KPAO2-Twr-Dec-07-2026-1600Z.mp3`, removing the need for nested subfolders) or targeted individually via `--input-file`.
- **Speech Density Planning:** Quiet general aviation frequencies can be sparse—in initial KPAO testing, weekday Ground/Tower archives yielded **0.5%–7.0% active speech** (versus **20.7%** on KPBI Ground and **21.6%** on a cockpit intercom recording). Reaching **1.5–3 hours of clean speech** for PoC training requires focusing on busier weekend/peak-hour Bay Area GA Tower/Approach feeds (16+ kbps) and/or multi-hour cockpit recordings.
- **Leakage-Free Split Rule:** Assign each recording to `train` (~85%) or `test` (~15%) **at the archive/date level**. Held-out test audio must come from a **separate recording day or session** so the same controller voice, ATIS code, active runway, and background weather/traffic pattern do not leak between training and evaluation.
- **Output:** Source files are moved out of `training/raw/` into `training/processed/` after successful segmentation so `training/raw/` stays clean as an intake inbox.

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
- **Output:** `training/staging/wavs/*.wav` (or `training/staging/<subset>/wavs/*.wav`) and `segments_manifest.csv` with schema:
  `clip_id, wav_path, source_file, airport, mount, facility, recording_date, utc_time, start_ms, end_ms, duration_sec`

### Stage 4 — Teacher Draft Auto-Labeling
- **Input:** `training/staging/wavs/*.wav`, `training/staging/segments_manifest.csv`, and the CTranslate2-converted US-ATC teacher model (`jeffreysuu/whisper-atc-finetuned`, `int8`).
- **Processing Logic:**
  - Transcribe each clip independently via `faster-whisper` with:
    - `language = "en"`, `beam_size = 5`
    - `vad_filter = False` (audio is already VAD-segmented)
    - `condition_on_previous_text = False` (prevents one bad clip from cascading hallucinations into the next clip)
    - **Generic US FAA `initial_prompt`** (`DEFAULT_PROMPT` in `src/atcaption/metadata.py` — standard FAA/CTAF phraseology and sample values; kept airport-agnostic by design so results stay comparable and benchmarks uncontaminated, overridable via `--prompt`).
  - Drop trivial/empty outputs (`len(transcript) < 2`).
  - Capture quality signals (`avg_logprob`, `no_speech_prob`, `compression_ratio`) to guide human triage.
- **Output:** `training/staging/drafts/<backend>_<model>.csv` adding `backend`, `model_id`, `draft_transcription`, `normalized_transcription`, `avg_logprob`, `no_speech_prob`, `compression_ratio`, `latency_sec`, and `audit_status = pending`.

### Stage 5 — Human-in-the-Loop Audit & Text Normalization
- **Input:** `training/staging/drafts/<backend>_<model>.csv` + `training/staging/wavs/*.wav`.
- **Audit Triage Strategy:**
  - **`test/` Split (Mandatory 100% Audit):** Every clip in the 15% held-out test set **must** be manually heard and verified so PoC Go/No-Go metrics (`>85%` callsign accuracy, `0` digit transpositions) measure ground truth rather than teacher bias.
  - **`train/` Split (Prioritized Audit):** Review lowest `avg_logprob` and high `compression_ratio` clips first (highest likelihood of hallucinations), followed by clips containing digits, frequencies, or N-numbers.
- **Reviewer Actions:**
  - **Approve:** Audio is clear single transmission and transcript matches verbatim.
  - **Edit:** Correct misheard callsigns, digits, fixes, or clipped words.
  - **Reject:** Drop unintelligible, heavily stepped-on (heterodyned), or mid-word truncated clips.
- **Deterministic Post-Audit Normalization:** Automatically strip non-speech bracket tags (e.g., `[static]`), collapse extra whitespace, enforce numeric digit formatting, and verify zero timestamp tokens.
- **Output:** `training/staging/drafts/<name>_audited.csv` preserving original draft columns alongside `audit_status` (`approved` / `edited` / `reject` / `pending`) and `final_transcription`.

### Stage 6 — Leakage-Free Packaging, Benchmark Promotion & Automated QA Gate
- **Training Data (`atcaption-train package`):** Copies approved `training/staging/` WAVs into session-isolated `train/` and `test/` folders (`releases/atc_lora_dataset_<version>/`), writes canonical UTF-8 `metadata.csv`, and enforces hard QA checks:
  1. **Zero Leakage:** Zero shared recording sessions between `train/` and `test/` — a session is `recording_date` + `airport` (same-day archives from one airport share controller voice/ATIS/runways and stay together; separate airports on the same day are independent sessions); unknown-date recordings (e.g. cockpit taps) isolate by `source_file`.
  2. **Split Ratio:** `test/` represents ~15% of total speech duration / clip count.
  3. **CSV & File Parity:** Every `file_name` in `metadata.csv` exists on disk, and no orphan `.wav` files exist.
  4. **Audio Compliance:** Every file is readable 16 kHz, mono, 16-bit PCM `.wav` within `1.0–15.0 s` and non-silent.
  5. **Text Compliance:** No empty strings, no bracketed tags (`[...]`), and no Whisper timestamp tokens.
  6. **Loader Check:** Successfully loads via Hugging Face `datasets` `AudioFolder` builder without errors.
- **Held-Out Evaluation Suites (`atcaption-train benchmark`):** Promotes 100% human-audited evaluation sessions out of `training/staging/` into self-contained `training/benchmarks/<name>/` directories (`gold.csv`, `wavs/`, `baselines/`) so frozen eval benchmarks are physically separated from training data.
  - **Two scoring methodologies coexist:** the frozen `baselines/*.json` reports were scored by the original scorer (no ATC harmonization); `baselines/normalized/*.json` re-scored the same pred CSVs with the current scorer, which applies `normalize_atc` (spoken-number conversion + known mishearing fixes) identically to reference and hypothesis. The toggle lives in `eval.py` (`atc_normalization` / `set_atc_normalization`, default ON); `training/scripts/rescore_pred.py --raw` reproduces the frozen methodology over any pred CSV.
  - **Production output post-processor:** `atcaption transcribe` (product CLI) / `atcaption-train eval --backend` accept `--post-normalize`, which applies `post_normalize_transcript` (light cleanup + `normalize_atc`) to `normalized_transcription` so drafts ship in the digit/terminology conventions of the gold references (`draft_transcription` stays raw). Idempotent; metrics are unaffected because the scorer harmonizes symmetrically.
  - **Location-aware airport hotwords:** CrispASR hotwords are inference-time only (Aho-Corasick logit bias under greedy decoding) and case-sensitive (Title Case for proper nouns). `frontend/tools/build_airport_index.py` builds `config/airport_coords.csv` from the public-domain OurAirports dataset (25k active US airports; re-run to refresh, `--extra` for private strips). `frontend/tools/find_airports.py --lat <lat> --lon <lon> --radius-km N --top-k K --hotwords-out FILE` emits the K nearest airport spoken names (Airport/Municipal Airport/International Airport/Airpark/... suffixes stripped; heliports excluded by default) as a hotword file. `--hotwords-file` is repeatable on `transcribe`/`eval`/`run_backend_eval.py` — pass `config/atc_hotwords.txt` plus `config/aircraft_airlines_hotwords.txt` plus the airport overlay (best measured configuration: all three — see the aircraft/airline bullet below). Benchmark hygiene: querying a benchmark airport's location puts that airport's name into the hotwords, so such runs are airport-conditioned and must be labeled separately from the frozen generic-vocab baselines.
  - **Degeneration guard (repetition loops):** greedy + hotword-biased decoding can fall into repetition attractor states on garbled/low-SNR audio (a phrase repeats 100-500x; per-clip WER >1000%). Measured: the runtime's own knobs do NOT stop it (`--frequency-penalty` 0.0-4.0, `--max-len`, `--no-fallback` all byte-identical). `src/atcaption/transcribers/degeneration.py` guards client-side: earliest word n-gram repeating 4+ times consecutively is truncated after its first occurrence (legitimate short repeats survive), plus a duration-scaled length backstop. Active by default in the CrispASR backend; flag surfaces as `TranscriptResult.degeneration_truncated`. Validated: truncates all observed loops, zero false positives across 266 v5-test clips.
  - **v7 — LDC-free retrain (license-clean product candidate):** v4/v5 train splits contained 984/400 clips of LDC94S14A (ATC0, paid-licensed, redistribution-restricted) — undocumented at the time. `releases/atc_lora_dataset_v7/` = v5 minus those 400 clips (1,004 train / 266 test; test split unchanged). v7 LoRA (identical recipe/seed to v6) improves held-out eval_loss 0.6599 → 0.6301 and beats v6 on WER in all 12 frozen-benchmark comparisons (e.g. E16 hwloc 12.8% → 10.9% raw / 12.0% → 10.0% ATC; KPAO hwloc 34.9% → 34.4% raw), with number-error rates down everywhere and callsigns flat except KPAO-clean (45.5% → 36.4% on 22 callsigns — within MPS run-to-run noise for a 20-clip suite). v4/v5/v6 artifacts are license-encumbered; v7 is the distributable line.
  - **Aircraft/airline hotwords (`config/aircraft_airlines_hotwords.txt`):** ~90 generic aircraft types (Cessna 172/Skyhawk, Skylane, Citation, Piper Cherokee/Seneca, Bonanza, King Air, Mooney, Cirrus SR22, Diamond, RV, **Sling/Sling TSi**, TBM, Pilatus PC-12, Gulfstream, …) + US airline radio callsigns (United, Delta, American, Southwest, Alaska, JetBlue, SkyWest, …). Standard spellings only (Seneca/Bonanza, not the colloquial misspellings); Title Case; no location leakage, so these runs stay baseline-comparable. Measured effect is surgical: on v7, adding this list improves 2 clips and regresses 0 across both frozen benchmarks — "T Band 900" → "TBM 900" (KPAO), "9213" → "213" (E16). Best-in-class numbers come from the full stack (generic + aircraft + location airports): KPAO 33.6% raw / 33.2% ATC, E16 10.6% raw / 9.8% ATC.
  - **v8 — Dec 11 batch + cumulative retrain (batch-vs-all comparison):** `releases/atc_lora_dataset_v8/` packages the audited Dec 11 2026 LiveATC/cockpit batch (194 train — cockpit `261212_1042`, KLGB, KMRY / 21 test — KSNA; session-level split, ~10% test) on top of v7. Two LoRA runs, identical recipe to v7 (3 epochs, r=64/α=128, seed 42, GGUF q8_0): `atc_v8_batch_cohere` (batch only, 194 train) and `atc_v8_all_cohere` (cumulative: v7 train + v8 train = 1,198 train; v7's 266-clip test split frozen as held-out). On the frozen benchmarks (generic+aircraft hotwords = `hwair`, clean mode) **v8_all ≥ v8_batch on both** — KPAO 32.8% vs 35.3% frozen WER, E16 6.7% vs 8.6% — and v8_all ≥ v7 (KPAO 33.6%, E16 12.0%); v8_batch trails v7 on KPAO (less data) but beats it on E16, because its 110 cockpit-intercom clips adapt the model to cockpit audio. That E16 gain is **domain transfer, not leakage**: the E16 source `GX010308_intercom_synced.wav` and v8's cockpit source `261212_1042.wav` are different recordings (differing size, duration, bit-depth, md5), and no `GX010308_*`/`KPAO2_*` gold clip appears in any v7/v8 split. **Model-only vs end-to-end:** rescoring the saved preds under the frozen scorer shows the production post-processor is near-WER-neutral — it lowercases (the frozen scorer already lowercases, so a no-op) and converts spoken numbers→digits (a wash: helps when gold uses digits, hurts when gold spells words, e.g. one KPAO clip's "Zero Zero"→"0" cost v8_batch 2 errors, 34.4%→35.3%). The production post-processor bullet's "metrics unaffected" holds exactly under the ATC scorer (symmetric harmonization) and approximately under the frozen scorer. Baselines persisted as `atc_v8_{batch,all}_cohere_q8_hwair_clean_{kpao,e16}.{csv,json}` + `normalized/*.json`; model-only is reproducible via `rescore_pred.py --pred-col draft_transcription --raw`.
  - **v9 — cumulative audited + cross-checked release (promoted 2026-12-17):** `releases/atc_lora_dataset_v9/` re-audits the whole v1–v7 corpus (all 446 suspect clips reviewed; 212 corrected, 27 rejected), adds the Dec 11–12 LiveATC/cockpit batch, the Dec 14 cockpit recording (100% audited) and the Dec 7 KPBI ground clips — **1,425 train / 93.0 min** + a 253-clip re-audited held-out test split (17.2 min); zero LDC, zero benchmark overlap. `atc_v9_cohere` (best checkpoint, eval_loss 0.4709 vs v8_all 0.6237 — different splits, not directly comparable) won the same-binary frozen re-benchmark (2026-12-17, local build `229953ca`, hwair hotwords, clean mode, q8_0, post-normalize): KPAO ATC-norm WER 31.9% → **30.6%** with num-err 50.0% → **39.5%** and callsigns 45.5% → **50.0%**; E16 WER 5.9% → **5.0%**, num-err 7.8% → **6.1%**, callsigns 100% → 94.4% (one clip — the honest counterpoint, alongside KPAO +ADS-B WER +0.4 pt). ADS-B-assisted baselines are separate tagged artifacts (`*_adsb_*`, `--post-format training`, location/session context at post-processing only). **Methodology fix landed with the promotion:** the CrispASR runtime biases on *every* non-empty line of `--hotwords-file`, so the configs' `#` comment headers were entering the trie as junk phrases — the shared CLI backend now strips comments/blank lines (`crispasr_backend._hotword_phrases`), all four hotword consumers agree, and per-phrase `^N` boost suffixes pass through everywhere (the runtime parses them as endpoint bonuses in server mode; the old "not expressible" assumption was stale). The regression suite was re-baselined on v9 (10/10 green) with one documented per-asset WER exception (clip 07: v9 gated-window regression "airport in sight" → "airport side", 0.18 ≤ 0.20 asset bound; v8_all reproduced the original golden exactly, full-clip v9 decodes correctly — isolation details in the manifest note). Baselines persisted as `atc_v9_cohere_q8_hwair_clean_{kpao,e16}*.json` + `normalized/*.json`.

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
├── README.md                               # Quickstart & product inference guide
├── pyproject.toml                          # Python 3.11 package & dependency manifest
├── docs/
│   └── liveatc-data-harnessing.md          # This engineering design document
├── src/atcaption/                          # SHARED installable package (production runtime; imported by training, never the reverse)
│   ├── cli.py                              # Production CLI (`atcaption`): transcribe (CrispASR) only
│   ├── manifest_jobs.py                    # Shared manifest -> draft-CSV batch runner (used by both CLIs)
│   ├── metadata.py                         # LiveATC filename parser, radio prompt & draft-CSV schema
│   ├── normalize.py                        # Deterministic transcript cleanup + ATC spoken-number harmonization
│   ├── airports.py                         # Airport index loading, haversine search, spoken-name derivation
│   └── transcribers/
│       ├── base.py                         # Pluggable Transcriber ABC & TranscriptResult
│       ├── degeneration.py                 # Repetition-loop guard (default-on for CrispASR)
│       └── crispasr_backend.py             # CrispASR GGUF CLI backend (Metal/CUDA/CPU) + hotwords
├── training/                               # TRAINING-ONLY distribution `atcaption-training` (dev-time; see training/README.md)
│   ├── pyproject.toml                      # Second installable package; console script `atcaption-train`
│   ├── cli.py                              # Dev CLI (`atcaption-train`): segment/transcribe/captions/compare/package/audit/eval/train/export/benchmark
│   ├── __main__.py                         # `python -m training` alternative entry point
│   ├── train.py                            # Apple Silicon MPS FP32 LoRA training & merging (Whisper + Cohere)
│   ├── export.py                           # Merged HF -> GGML / Q5_1 / CT2 (Whisper) or CrispASR GGUF (Cohere)
│   ├── packager.py                         # Session-isolated AudioFolder packager & QA gate
│   ├── segmenter.py                        # ffmpeg decode + Silero VAD + -1 dBFS WAV writer
│   ├── captions.py                         # YouTube auto-caption normalization & clip mapping
│   ├── eval.py                             # Aviation WER/digit/callsign eval & benchmark promotion
│   ├── audit.py                            # Local web audio/transcript review server
│   ├── transcribers/                       # Teacher/eval backends + create_teacher_transcriber
│   │   │                                   #   factory (crispasr delegates to the shared package)
│   │   ├── faster_whisper_backend.py       # HF -> CT2 converter + faster-whisper engine
│   │   ├── gemini_backend.py               # Optional Gemini multimodal audio adapter
│   │   ├── whisper_cpp_backend.py          # Local whisper-cli backend for GGML .bin verification
│   │   ├── moonshine_backend.py            # Moonshine edge ASR via HF Transformers
│   │   └── cohere_backend.py               # Cohere Transcribe 2 via HF Transformers (needs 5.x venv)
│   ├── scripts/
│   │   ├── run_backend_eval.py             # Standalone eval runner for lean inference venvs
│   │   ├── rescore_pred.py                 # Re-score a pred CSV raw (frozen) or ATC-harmonized
│   │   ├── compare_benchmarks.py           # Markdown comparison table across baseline JSONs
│   │   ├── smoke_cohere_lora.py            # LoRA mechanics smoke test for cohere_asr_v2 (train/merge/parity)
│   │   └── convert-cohere-asr-v2-to-gguf.py # Upstream CrispASR HF -> GGUF converter (v6/v7 export path)
│   ├── raw/                                # Incoming LiveATC MP3s & cockpit recordings (gitignored)
│   ├── processed/                          # Processed raw files moved out of raw/ after segmentation (gitignored)
│   ├── staging/                            # Training workspace: manifests, WAVs, drafts & audits (gitignored)
│   │   ├── wavs/
│   │   ├── segments_manifest.csv
│   │   ├── drafts/
│   │   └── flying_salesman_imc/            # Segmented IMC cockpit flight clips ready for audit
│   │       ├── wavs/
│   │       ├── segments_manifest.csv
│   │       └── drafts/
│   │           └── jeffreysuu_imc.csv
│   └── benchmarks/                         # Frozen held-out gold eval sets, never used for training (gitignored)
        ├── cockpit_e16/                    # 28 San Martin cockpit clips (gold.csv + wavs/ + baselines/)
        └── liveatc_kpao/                   # 20 Dec 7 KPAO LiveATC clips (gold.csv + wavs/ + baselines/)
├── deploy/
│   └── version.py                          # VERSION manifest generator (git sha, model version, checksums)
├── frontend/                               # PRODUCTION Raspberry Pi pipeline (see frontend/README.md & frontend/REQUIREMENTS.md)
│   ├── REQUIREMENTS.md                     # Pi frontend architecture, IPC & implementation task list
│   ├── ipc/contract.json                   # Single-source-of-truth Unix-socket IPC wire contract
│   ├── daemon/                             # Dependency-light cockpit daemon (`atcaption-daemon`, `atcaption-harness`)
│   ├── app/                                # Flutter cockpit kiosk app (`flutter-pi` target)
│   ├── ui/sample_code.dart                 # Visual design mock
│   └── tools/
│       ├── find_airports.py                # Airports near a lat/lon -> hotword file for inference
│       └── build_airport_index.py          # Build config/airport_coords.csv from OurAirports (public domain)
├── config/
│   ├── atc_hotwords.txt                    # Generic FAA/CTAF hotword vocabulary (CrispASR greedy biasing)
│   ├── aircraft_airlines_hotwords.txt      # Generic aircraft-type + airline hotwords (no location leakage)
│   └── airport_coords.csv                  # US airport -> lat/lon index for location-aware hotwords
├── models/                                 # Cached CT2 int8 teacher weights, LoRA runs, CrispASR binary (gitignored)
└── releases/                               # Release artifacts (gitignored except releases/model/README.md)
    ├── model/                              # FINAL deployable model: v7 q8_0 GGUF (+ f16, train summary, README)
    └── atc_lora_dataset_v7/                # Current license-clean release (v5 minus 400 LDC94S14A clips)
        ├── README.md                       # Provenance, license status, train command, benchmark results
        ├── metadata.csv                    # UTF-8: file_name,transcription
        ├── train/                          # 1,004 clips (67.5 min)
        └── test/                           # 266 clips (18.2 min; identical to v5's test split)
```

Historical releases `atc_lora_dataset_v1/`–`v5/` also exist locally; v4/v5 contain LDC94S14A material and are **not distributable** (v7 supersedes them).

### Contract Handed Off to LoRA Training
The downstream MacBook M5 (`peft` + PyTorch MPS) training stage consumes `releases/atc_lora_dataset_v7/` directly (AudioFolder layout via `metadata.csv`) and relies on three guarantees:
1. Every `.wav` is 16 kHz, mono, 16-bit PCM, peak-normalized to `-1 dBFS`, and represents a single radio transmission (`1.0–15.0 s`).
2. Every `transcription` is normalized plain text with consistent digits and zero timestamps or bracket tags.
3. The `test/` split is 100% human-audited and session-isolated, providing a trustworthy benchmark for the PoC Go/No-Go gate (status in PRD §5: E16 callsigns pass at 94.4%; KPAO callsigns and zero-transposition targets not yet met).
