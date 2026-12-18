# Product Requirements Document (PRD): ATCaption

**Project:** ATCaption — Cockpit Live ATC Radio Transcriber  
**Status:** Desktop PoC & Milestone 1 software complete — **`v9`** Cohere model shipped (2026-12-17; supersedes `v8_all`); Pi daemon, test harness, and Flutter kiosk UI complete (P0–P3 ✅; 470 daemon + 83 Flutter tests); hardware plan updated to Pi 5 + tethered 5" HDMI display + internal Stratux `gen_gdl90` (GDL 90 UDP:4000) with manual airport fallback; P4–P6 in progress  
**Target Platform:** Raspberry Pi 5 (Desktop-First PoC on Apple Silicon MacBook M5)  
**Target Budget:** $250 – $500 USD  
**Related Docs:** [README.md](README.md) | [LiveATC Data Harnessing Eng Doc](docs/liveatc-data-harnessing.md) | [Pi Frontend Requirements](frontend/REQUIREMENTS.md)  
**Last Updated:** 2026-12-16

---

## 1. Executive Summary

### Problem Statement & Vision
General aviation pilots operating in busy airspace (e.g., NorCal Approach, Class C/D towers, flight following) frequently receive rapid, multi-part ATC clearances containing critical numeric values—altitudes, headings, frequencies, squawk codes, runways, and altimeter settings—over noisy VHF radio. Missing a single digit increases cockpit workload and requires repeated readback requests.

**ATCaption** is a compact, 100% offline cockpit device that taps pilot headset radio audio via a 3.5mm inline splitter, transcribes live US FAA ATC transmissions locally in real time, and presents high-contrast, glanceable captions with critical clearance parameters and the ownship callsign visually highlighted on a small cockpit display.

### Core Design Constraints
- **100% Offline Operation:** Zero internet or cellular dependency in flight; all VAD, speech-to-text, and optional post-processing run locally on-device.
- **Cockpit Power:** Powered directly by a built-in cockpit USB-C PD port (5V/5A, 27W for Raspberry Pi 5).
- **Audio Input:** 3.5mm tap inline with a dual-plug general aviation (GA) pilot headset without degrading headset audio quality or causing impedance drops.
- **Compute Ecosystem:** Raspberry Pi platform (Raspberry Pi 5 8GB).
- **Target Hardware Budget:** $250 – $500 total BOM.
- **Phraseology Domain:** US FAA general aviation radio communications.

### Safety & Regulatory Scope
> **Non-Certified Situational Awareness Aid Only.** ATCaption is a portable, non-TSO'd, secondary visual reference. It does not replace primary audio monitoring, ATC readbacks, or certified avionics. Its inline headset tap must remain passive/isolated so that any device power loss or failure cannot interrupt pilot-to-panel headset audio.

---

## 2. Core Functionality & Requirements

### 2.1 Audio Capture & Segmentation
- Continuously sample mono audio at **16 kHz** from the USB audio interface fed by the headset tap.
- **Runtime segmentation is handled by the STT engine, not a separate VAD stage.** Measured on the Cohere/CrispASR path: placing Silero VAD in front of the transcriber *worsens* WER and roughly halves throughput — the model chunks long audio itself (up to 35 s internally). The runtime feeds CrispASR audio segments directly; a lightweight energy gate may precede it only to skip sustained silence for power saving.
- **Silero VAD (ONNX) is a dataset-creation tool only**: it slices raw LiveATC/cockpit recordings into single-transmission training clips with VHF-tuned thresholds (eng doc Stage 2–3). It is not part of the inference runtime.
- Stuck-mic and repetition failure modes are handled at decode time by the **degeneration guard** (repetition-loop truncation, default-on in the CrispASR backend) instead of a hard clip cap.

### 2.2 Real-Time Offline Speech-to-Text (STT)
- Transcribe short ATC bursts (typically **2–6 seconds**) locally using the **CrispASR** runtime with **Cohere Transcribe 2 Nano**, fine-tuned on US FAA audio (custom LoRA merged and quantized to GGUF **`q8_0`**, ~481 MB file, ~0.7 GB resident). Current product model: **`v9`** (1,425 train clips / 93.0 min, LDC-free; supersedes `v8_all`/v7 — see [releases/model/README.md](releases/model/README.md) & §4.3.1).
- Domain conditioning is **inference-time hotword biasing** (Aho-Corasick logit bias under greedy decoding; swappable per invocation, no retraining), assembled by the daemon into a **4-layer decoder hotword stack**:
  1. `config/atc_hotwords.txt` — generic FAA/CTAF phraseology,
  2. `config/aircraft_airlines_hotwords.txt` — ~90 aircraft types + US airline radio callsigns,
  3. a **location overlay** generated from the ownship position (Stratux GDL 90 GPS fix or manual airport-code fallback) via `frontend/tools/find_airports.py` / `atcaption.airports` (K nearest airports → spoken names, e.g. `Palo Alto`, `San Martin`),
  4. **ownship callsign** (`TAIL`, configured by the pilot).
  Dynamic **nearby ADS-B traffic callsigns** from the internal Stratux `gen_gdl90` GDL 90 stream (P4.5) deliberately stay **out of the decoder trie** — KPAO/E16 measurements showed 20–30 dynamic tails cause cross-talk regressions on non-callsign tokens (runways, AWOS numbers) — and instead feed post-processing via `PostProcessContext.nearby_callsigns` (omitted cleanly when the stream is unavailable).
- Standardize transcript output to **numeric digits** (`270`, `29.92`, `135.15`, `1200`) rather than spelled-out words via the extensible, pure-stdlib **`atcaption.postprocess`** plugin pipeline (digits, AWOS dew point, and airport runway validation via `config/airport_runways.csv`) for instant cockpit scanability.

### 2.3 Entity Highlighting & Optional LLM Parsing
- **MVP (regex pipeline):** Use zero-overhead Python **regular expressions (`regex`)** to detect and color-highlight high-priority items in real time:
  - Ownship callsign / tail number
  - Altitudes & flight levels
  - Headings & runway assignments
  - Squawk codes
  - Radio frequencies & altimeter settings
  - Key clearance verbs (`cleared to land`, `cleared for takeoff`, `hold short`, `maintain`)
- **Future Optional Stage (Local LLM Parsing):** Run a compact 3B quantized LLM (e.g., **Qwen 2.5 3B**, **Llama 3.2 3B**, or **Phi-4-mini** via Ollama / `llama.cpp`) to correct residual phonetic errors and structure messy transcripts into scannable flight strips (e.g., `CLEARED TO LAND | RWY 27L | WIND 250@8`).

### 2.4 Cockpit Display UI
- Full-screen, distraction-free kiosk interface (Flutter via `flutter-pi` kiosk; see [frontend/REQUIREMENTS.md](frontend/REQUIREMENTS.md)) sized for a 5-inch to 7-inch cockpit screen (500+ nits recommended for sunlight legibility).
- Large, high-contrast typography with color-coded badges/highlights for callsigns and numeric clearances.
- Scrolling chronological feed of recent transmissions with timestamps (auto-scrolling to newest).
- Day / Night high-contrast display modes.
- Minimal touch controls suitable for turbulence: hotword-profile switcher (aircraft/facility presets + GPS airport-overlay refresh), clear screen, and pause/mute capture.

---

## 3. Hardware Architecture & Choices

### 3.1 Compute Platform Selection
- **Selected Platform:** **Raspberry Pi 5 (8GB)** with **Raspberry Pi 5 Active Cooler**.
  - Fits the user's Raspberry Pi ecosystem preference and $250–$500 budget.
  - Powers directly from a cockpit **5V/5A (27W) USB-C PD** port without trigger cables or barrel adapters.
  - *Fallback Power Option:* For aircraft equipped only with 14V/28V DC accessory sockets instead of USB-C PD, use a wide-input **12V/24V-to-USB-C PD buck converter (30W–45W)**.
- **Evaluated Alternative (Not Selected):** **NVIDIA Jetson Orin Nano Super Developer Kit** (67 TOPS, configurable 7W/15W/25W power modes; supports `faster-whisper` on GPU). Provides lower latency for heavy AI stacks, but exits the Raspberry Pi ecosystem and increases power/adapter complexity.

### 3.2 Compute & AI Acceleration Trade-Off (Pi 5 CPU vs. AI HAT+ 2)
For short **5-second ATC radio calls**, the text decoder runs sequentially token-by-token, making CPU execution on Pi 5 fast enough without dedicated NPU hardware unless a local LLM runs concurrently. Sizing below was done for the original Whisper plan; the current Cohere Nano `q8_0` path has a comparable CPU budget (481 MB model, ~0.7 GB RAM — verified on desktop; Pi figure projected).

| Metric (5s ATC Clip) | Raspberry Pi 5 CPU (`whisper.cpp`) | Pi 5 + AI HAT+ 2 (Hailo-10H NPU, 40 TOPS / 8GB RAM) |
| :--- | :--- | :--- |
| **Whisper-Base (5s clip)** | **~0.5 – 1.0 sec** | **~0.2 – 0.4 sec** |
| **Whisper-Small (5s clip)** | **~1.5 – 2.5 sec** | **~0.6 – 1.0 sec** |
| **Model Load Time** | **~0.5 – 1.5 sec** (stays warm in RAM) | **~3.9 sec** (Base) / **~11.9 sec** (Small) |
| **CPU Load During Audio** | High (**60%–90%** across 4 cores) | Low (**<15%**; NPU handles math) |
| **Power Draw** | **~8W – 11W** under burst load | **~10W – 13W** (adds ~2.5W for NPU) |

- **MVP Decision:** **Defer the Raspberry Pi AI HAT+ 2 (~$200)**. Running CrispASR (Cohere Nano `q8_0`, 481 MB) on the Pi 5 CPU is projected to meet real-time needs (~2–4 s per 5 s clip; to be verified on hardware) while saving ~$200 and reducing power draw. Note: the Hailo NPU accelerates vision/Whisper-class models — it does **not** accelerate CrispASR GGUF inference, so an NPU upgrade path would require revisiting the STT engine (see Milestone 4).
- **Upgrade Path:** Add **AI HAT+ 2 (Hailo-10H with 8GB dedicated RAM)** in a later milestone only if enabling concurrent local LLM flight-strip parsing. *(Note: Avoid older Hailo-8L / Hailo-8 HATs, which only accelerate vision models.)*

### 3.3 Audio Signal Chain (Pilot Headset Tap)
To capture clean VHF radio audio without alternator whine, clipping, or panel impedance mismatch:
1. **Headset Splitter:** **Wirenest Aviation Headset Audio Recording 3.5mm Adapter** — sits inline between dual-plug GA headset plugs (**PJ-055 / PJ-068**) and the panel jack without causing impedance drops.
2. **Noise Isolation:** **Kopul GLI-35 Ground Loop Isolator** — strips alternator/avionics hum; add an inline attenuator cable if intercom output levels clip the ADC.
3. **USB Audio Interface:** **StarTech.com USB Stereo Audio Adapter** — converts 3.5mm analog line-in to USB digital audio for the Pi 5.

### 3.4 Cockpit Display
- **Selected Display:** **Tethered 5-inch landscape HDMI Capacitive Touch Display** (~800×480 / 1024×600, 500+ nits recommended for glare resistance; UI layout remains responsive up to 7" 1280×800).
- Connects to the tucked-away Pi 5 box via a flexible **Micro-HDMI → HDMI** video cable + **USB** touch/power cable so the Pi 5 and its Stratux GPS/ADS-B antennas can be placed aside near a window with clear sky view while only the thin 5" screen mounts up front.

### 3.5 Estimated Bill of Materials (BOM)

| Component | MVP (CrispASR on CPU) | Expanded (+ AI HAT+ 2) | Notes |
| :--- | :---: | :---: | :--- |
| Raspberry Pi 5 (8GB) + Active Cooler (+ RTC cell) | Included | Included | Core compute, RTC & thermal management |
| Tethered 5" HDMI Capacitive Touch Display | Included | Included | Micro-HDMI video + USB `evdev` touch/power; Pi tucked aside |
| Compact 4-port USB Hub + Micro-HDMI / USB Cables | Included | Included | Connects 5 USB peripherals across 4 Pi 5 USB-A ports |
| Reused Crew Dog Stratux USB Sensors (GPYes + 1090 SDR + v3 978 UATRadio) | Reused ($0) | Reused ($0) | Internal `gen_gdl90` GDL 90 UDP:4000 feed (no Wi-Fi AP/EFB/AHRS, no GPS HAT) |
| Wirenest Aviation 3.5mm Recording Adapter | Included | Included | Inline PJ-055/PJ-068 tap |
| Kopul GLI-35 Ground Loop Isolator | Included | Included | Strips alternator/avionics hum |
| StarTech.com USB Stereo Audio Adapter | Included | Included | Analog 3.5mm to USB capture |
| High-Endurance MicroSD Card, 5V/5A USB-C PD Supply, Case/Mount | Included | Included | Sized for Pi 5 + radios + screen |
| Raspberry Pi AI HAT+ 2 (Hailo-10H, 8GB) | *Deferred* | Included (~$200) | Required only for concurrent LLM / NPU offload |
| **Estimated Total** | **~$245 – $300** | **~$445 – $500** | Within $250 – $500 target budget |

---

## 4. Software Architecture, Model & Data Strategy

### 4.1 End-to-End Runtime Pipeline

```mermaid
flowchart LR
    A["Headset Tap (3.5mm)"] --> B["Kopul GLI-35 Isolator"]
    B --> C["StarTech USB Audio (16kHz Mono)"]
    C --> D["CrispASR Server Runtime<br/>(Cohere Nano v9 LoRA, GGUF q8_0,<br/>greedy decode)"]
    STX["Internal Stratux gen_gdl90<br/>(GDL 90 UDP:4000, fail-open -> manual airport)"] -.->|"GPS + nearby traffic callsigns"| D
    HW["5-Layer Hotwords<br/>(ATC + airlines + airport + ownship + GDL 90 traffic)"] -.-> D
    D --> E["Degeneration Guard + Plugin Post-Process (+ runways)"]
    E --> F["Flutter UI Regex Highlighter<br/>(Cockpit Kiosk / flutter-pi)"]
    E -.->|"Optional Future Stage"| G["Local 3B LLM (Qwen/Llama/Phi)"]
    F --> H["Tethered 5in HDMI Touch Display"]
    G -.-> H
```

### 4.2 Runtime Software Stack
- **Operating System:** Raspberry Pi OS 64-bit (Debian-based).
- **Speech-to-Text Engine:** **CrispASR** (ggml runtime; prebuilt macOS Metal / Linux x86_64 / Linux ARM64 CPU binaries) executing the merged Cohere Transcribe 2 Nano LoRA quantized to GGUF **`q8_0`** (~481 MB file, ~0.7 GB resident warm in RAM), **greedy decoding** (required for hotword biasing; beam search buys ~0 WER at 2×+ the cost and disables hotwords).
- **Hotword biasing:** Aho-Corasick logit bias from the vocabulary files in §2.2; case-sensitive (Title Case for proper nouns); optional per-phrase boost (`Name^4.0`, default 2.0).
- **Voice Activity Detection:** **dataset creation only** (Silero VAD ONNX, VHF-tuned: `VAD_THRESHOLD = 0.45`, `MIN_SPEECH_MS = 600`, `MIN_SILENCE_MS = 350`, `SPEECH_PAD_MS = 180`, `MAX_CLIP_SEC = 15.0`). Not in the inference runtime — measured to worsen WER on the Cohere path, which chunks long audio itself.
- **Post-Processing:** deterministic transcript post-normalizer (`--post-normalize`: digit/terminology harmonization, idempotent) + default-on **degeneration guard** (repetition-loop truncation; the runtime's own knobs were measured unable to stop these loops) + Python `regex` matcher for tail numbers, altitudes, headings, runways, squawks, and frequencies.
- **Display UI:** Full-screen kiosk application in **Flutter** running via **`flutter-pi`** (DRM/KMS, no X11/Wayland; see [frontend/REQUIREMENTS.md](frontend/REQUIREMENTS.md)).

### 4.3 Model Selection & LoRA Fine-Tuning Strategy
- **Base Model (product):** **`CohereLabs/cohere-transcribe-2.0-nano`** (Apache 2.0), chosen over the original Whisper plan after measured bake-offs (§4.3.1). The 2B Cohere Transcribe 2 variant was evaluated and **ruled out for Pi 5** (too large); Nano at `q8_0` (481 MB) fits the edge budget.
- **Legacy / teacher models (still in use for dataset auto-labeling and as baselines):**
  - `jeffreysuu/whisper-atc-finetuned` — fine-tuned on US FAA LiveATC feeds (SFO/JFK/IAH); the draft-labeling **teacher** and a strong reference baseline.
  - `openai/whisper-small.en` — original PoC base (v1–v4 release line); superseded as the product path.
  - `cody-li/ft_wspr_sm_jt_64_128_fold1` — reference `whisper-small.en` LoRA architecture (`r=64`, `alpha=128`); the LoRA config carried over to the Cohere runs.

#### 4.3.1 Why the product moved from Whisper to Cohere (decision record)
Measured on the two frozen benchmarks — KPAO (LiveATC tower/ground, 20 clips) and E16 (San Martin cockpit intercom, 28 clips), raw scoring, inference-only latency on Apple Silicon Metal:

| Model | KPAO WER | E16 WER | Callsign (E16) | Latency / clip |
| :--- | :---: | :---: | :---: | :---: |
| vanilla whisper-small.en | 57.1% | 34.0% | 11.1% | ~1.6 s |
| our Whisper LoRA v4 (Q5_1 GGML) | 42.9% | 27.6% | 66.7% | ~0.6 s |
| jeffreysuu Whisper ATC teacher (faster-whisper, CPU) | 35.7% | 18.1% | 88.9% | ~6–7 s |
| Cohere Nano q8 zero-shot | 64.7% | 40.4% | 83.3% | ~0.13 s |
| **Cohere Nano v7 LoRA + full hotword stack** | **33.6%** | **10.6%** | **94.4%** | **~0.12–0.14 s** |

- **Quality:** the Whisper line plateaued (best in-house LoRA: 42.9% / 27.6%). The fine-tuned Cohere path reaches **33.6% / 10.6%** — beating even the 6–7 s Whisper *teacher* on both sets — with E16 callsign accuracy at 94.4% and E16 number-error rates down to 15.7% (ATC-norm) / 18.8% (raw), while KPAO number-error rate sits at 30.3% (raw).
- **Speed:** CrispASR greedy inference is ~12× faster than whisper-small.en and ~50× faster than the teacher (0.12–0.14 s vs ~1.6 s / 6–7 s per clip). On Pi 5, the 481 MB `q8_0` model + ~0.7 GB RSS fits with headroom; projected ~2–4 s per 5 s clip on ARM64 CPU (to verify on hardware).
- **Hotword biasing:** CrispASR supports inference-time Aho-Corasick logit biasing — swappable vocabulary, no retraining — which is what makes the location-aware airport overlays (§2.2) and the aircraft/airline lists possible. Whisper's only conditioning lever (`initial_prompt`) offers no token-level bias and proved unreliable.
- **Honest trade-off:** zero-shot Cohere Nano is *worse* than zero-shot whisper-small.en on KPAO (64.7% vs 57.1%) — the Cohere path only pays off **after** LoRA fine-tuning + hotwords, whereas the Whisper line was usable out of the box.
- **Licensing:** Cohere base is Apache 2.0; combined with the LDC-free v7 dataset (§4.4), the product line is cleanly distributable.

- **Training Workflow (Apple Silicon MacBook M5, 64GB Unified Memory):**
  - Train standard **FP32 LoRA** with Hugging Face `peft` on PyTorch **MPS** (~4–8 GB RAM usage, `dataloader_num_workers=0`).
  - *Important:* Skip NVIDIA-only `bitsandbytes` QLoRA.
  - **Freeze BatchNorm running statistics** (`momentum=0.0`) during training: the Cohere encoder has 24 BatchNorms whose running stats drift during training and corrupt merged exports (adapters carry weights only, base+adapter uses pristine stats) — observed 0.66 vs 1.12 eval loss before the fix.
  - Expected training time: v7 (1,004 clips / 67.5 min) trained + evaluated + exported in **< 30 minutes** on MPS; scale linearly with dataset size (~15–30 min per hour of audio).
  - Merge LoRA adapters directly into the base weights via `merge_and_unload()` (**zero runtime latency penalty**), convert to GGUF via the CrispASR converter (`training/scripts/convert-cohere-asr-v2-to-gguf.py`), and quantize to **`q8_0`** (the deployment artifact).

### 4.4 Dataset Strategy & Formatting Rules
- **Data Sourcing:**
  - Download local US FAA archived MP3s from **LiveATC.net** covering target airports and approach facilities.
  - *Why not public corpora alone:* Pure US FAA datasets like **ATC0 (`LDC94S14A`)** require an LDC license, while free Hugging Face datasets (`jacktol/ATC-ASR-Dataset` [8,120 rows], superseding `jacktol/atc-dataset` [14,795 rows]) come primarily from European/international airspace (UWB-ATCC + ATCO2).
  - *Licensing enforcement (v7):* an earlier release line (v4/v5) inadvertently staged 400 LDC94S14A clips into the train split. **`releases/atc_lora_dataset_v7/` removes them** (1,004 train / 266 test), making the product line license-clean; v4/v5/v6 artifacts are license-encumbered and must not be redistributed.
- **Volume Targets:**
  - **Minimum Viable Adaptation (PoC):** **1.5 – 3 hours** (~1,000 – 2,500 clips of 3–6 seconds each).
  - **Recommended Sweet Spot:** **5 – 10 hours** (~3,500 – 8,000 clips).
  - **Actual v7:** 1,004 train clips / 67.5 min + 266-clip held-out test — below the PoC target but sufficient to validate the pipeline end-to-end; scaling toward the sweet spot remains a Milestone 3 goal.
- **Auto-Labeling Pipeline:**
  1. Slice LiveATC MP3s into 16 kHz mono WAVs using Silero VAD (`silero-vad[audio,onnx-cpu]`).
  2. Generate draft transcripts via `faster-whisper` (`int8`, `beam_size=5`, `vad_filter=False`, `condition_on_previous_text=False`) using `large-v3` or an aviation-tuned teacher converted with `ct2-transformers-converter`:
     ```bash
     ct2-transformers-converter \
       --model jeffreysuu/whisper-atc-finetuned \
       --output_dir ./ct2_us_atc_teacher \
       --quantization int8
     ```
  3. Manually audit draft transcripts with focus on callsigns, runways, altitudes, headings, squawk codes, and frequencies.
- **Dataset Directory & Formatting Rules:**
  - Use Hugging Face `AudioFolder` layout with a **15% held-out test split sourced from a separate recording day/session**:
    ```text
    atc_lora_dataset/
    ├── metadata.csv
    ├── train/
    │   ├── atc_00001.wav
    │   └── ...
    └── test/
        ├── atc_00851.wav
        └── ...
    ```
  - `metadata.csv`: UTF-8 CSV with `file_name` and quoted `transcription` columns (e.g., `train/atc_00001.wav,"Cessna 532SL, Palo Alto Tower, enter right downwind runway 31, altimeter 29.92."`).
  - **Audio Specs:** 16 kHz, mono, 16-bit PCM `.wav`, 1.0–15.0 seconds per clip, peak-normalized to **-1 dBFS** (`0.89` linear peak).
  - **Single Transmissions Only:** Each `.wav` clip must represent a **single radio transmission** (one PTT key-up, ~2–8s), not a multi-turn conversation.
  - **No Timestamps:** Omit timestamps from `transcription`; Whisper trains with `<|notimestamps|>` by default.
  - **Text Normalization:** Standardize on digits (`270`, `29.92`, `135.15`), keep US callsigns/fixes consistent, and strip non-speech bracket tags such as `[static]`.

---

## 5. Proof of Concept (PoC) Plan — Desktop-First Validation

### Objective
Validate US FAA transcription quality and latency on a **MacBook M5** using the **exact quantized GGUF weights** intended for the Raspberry Pi 5 *before* purchasing hardware or building the UI.

### Status: desktop validation COMPLETE (v7 PoC exit criteria; `v8_all` shipped 2026-12; `v9` shipped 2026-12-17)
Executed against the frozen KPAO/E16 benchmarks and the 266-clip v5-test split with the CrispASR runtime; **`v8_all`** subsequently shipped (see [releases/model/README.md](releases/model/README.md): **E16 WER 6.7% / 100.0% callsigns**, **KPAO WER 32.8% / 45.5% callsigns**), and **`v9`** superseded it on 2026-12-17 (**KPAO 30.6% / E16 5.0% ATC-norm WER**; KPAO num-err 50.0% → 39.5% — full comparison + the one E16 callsign-clip counterpoint in the release README). Physical Pi 5 hardware bring-up (Milestone 2) is the next hardware gate.

### Execution Phases (as executed)
1. **Phase 1 — Collect & Prepare Dataset:** LiveATC archives + cockpit intercom recordings → Silero VAD slicing → jeffreysuu teacher drafts → human audit → normalized AudioFolder releases (v1 → v7; v7 = license-clean, LDC-free).
2. **Phase 2 — Establish Baselines:** frozen gold sets with per-model baseline reports (`training/benchmarks/*/baselines/`), both scoring methodologies (raw + ATC-harmonized), including the Whisper-line and zero-shot references in §4.3.1.
3. **Phase 3 — Train, Merge & Quantize LoRA:** Cohere Nano FP32 LoRA on MPS (BatchNorm stats frozen) → merge → GGUF `q8_0`.
4. **Phase 4 — End-to-End Replay:** held-out clips through the CrispASR + hotword + post-normalize pipeline, with the location overlay generated from the benchmark airport's own coordinates (airport-conditioned runs labeled separately from frozen generic-vocab baselines).

### PoC Go / No-Go Exit Criteria (current v7 status)
- **Callsign Recognition Accuracy:** target **> 85%** — E16: **94.4% ✅**; KPAO: 40.9% ❌ (real-archive tower/ground audio is the hardest domain; remaining errors cluster on noisy-ground callsign digits).
- **Numeric Integrity:** target **zero digit transpositions** on critical clearance numbers — ❌ not met (E16 number-error rate 15.7% ATC-norm / 18.8% raw with the full hotword stack, down from 25–31%; KPAO number talk at 30.3% raw remains the top error cluster).
- **Silence / Static Gating:** ✅ no silence hallucinations observed; the Cohere path's failure mode (repetition loops on degraded audio) is contained by the default-on degeneration guard (zero false positives across 266 test clips).
- **Usability:** 0.12–0.14 s/clip inference (Metal) — ✅ large latency headroom; the Pi 5 CPU figure is pending hardware verification.

---

## 6. Future Milestone Plans (Roadmap)

### Milestone 0 — Desktop PoC & Model Validation ✅ DONE (v7, 2026-12)
- LiveATC dataset slicing/auto-labeling pipeline built and exercised (releases v1 → v7); Cohere Transcribe 2 Nano LoRA trained on MacBook M5, exported to GGUF `q8_0`; validated on frozen KPAO/E16 benchmarks (decision record §4.3.1). The original `whisper-small.en` + `Q5_1` scope was superseded by the measured Cohere bake-off; exit-criteria status in §5.

### Milestone 1 — Desktop Live-Caption UI & Regex Highlighter ✅ DONE (2026-12-15)
- High-contrast cockpit kiosk UI built (`frontend/app/` backed by `frontend/daemon/` over Unix-socket IPC; P0–P3 complete in [frontend/REQUIREMENTS.md](frontend/REQUIREMENTS.md); **470 Python + 83 Dart tests** green, `pi5-64` ARM64 cross-build verified).
- Implemented Dart `regex` entity highlighting (`transcript_highlighter.dart`) for tail numbers, altitudes, headings, runways, squawks, frequencies, and altimeter settings, plus queue-drop warning cards and auto-scroll.
- Added unified daemon hotword management (generic + aircraft/airline lists + airport overlays via `atcaption.airports`, ownship callsign layer, and extensible `atcaption.postprocess` plugin pipeline + runway data); remaining Mac integration work (`P4`, incl. Stratux GDL 90 `0x00`/`0x0A`/`0x14` + 5th traffic hotword layer) is tracked in [frontend/REQUIREMENTS.md](frontend/REQUIREMENTS.md) §15.

### Milestone 2 — Raspberry Pi 5 Hardware Bring-Up & Ground Test
- Procure and assemble the BOM: Raspberry Pi 5 (8GB) + Active Cooler + RTC cell, tethered **5" HDMI capacitive touch display** + compact USB hub, reused Crew Dog Stratux USB sensors (GPYes GPS, 1090 SDR, red v3 978 UATRadio), Wirenest 3.5mm adapter, Kopul GLI-35 isolator, and StarTech USB audio adapter.
- Deploy CrispASR (Linux ARM64 CPU build) + `atcaption-daemon` + `flutter-pi` + internal-only Stratux `gen_gdl90` (GDL 90 UDP:4000, no Wi-Fi AP/EFB/AHRS, manual airport-code fallback) on Raspberry Pi OS Lite 64-bit (`P5`).
- Verify on-device performance targets: **~2–4 s** transcription per 5 s clip (measured alongside `gen_gdl90` on core 3), thermal stability under sustained load, and clean 5V/5A USB-C PD power behavior.
- Conduct in-aircraft **ground engine-run test** to verify zero alternator whine, zero audio clipping, zero headset impedance/volume degradation, live GDL 90 GPS/traffic updates, and seamless manual airport fallback (`P6`).

### Milestone 3 — Cockpit Enclosure, Flight Testing & Real-Audio Fine-Tuning
- Design/build a compact cockpit-mountable enclosure for the tucked-away Pi 5 + Stratux antennas with active cooling airflow, plus a mount + sunlight glare hood for the tethered 5" HDMI screen.
- Record real in-flight headset-tap audio (with pilot consent/safety pilot) and expand the training dataset toward **5–10 hours** (`v9` stands at **93.0 min**) to adapt to genuine cockpit intercom acoustics and engine noise; keep every release license-clean (no LDC material).
- Iterate on typography, contrast, and touch ergonomics based on VFR/IFR flight-test feedback.

### Milestone 4 — Optional AI HAT+ 2 & Smart Cockpit Extensions
- Evaluate adding the **Raspberry Pi AI HAT+ 2 (Hailo-10H)** only for a concurrent 3B quantized LLM (**Qwen 2.5 3B / Llama 3.2 3B / Phi-4-mini**) for structured flight strips and phonetic error correction — the NPU does not accelerate CrispASR GGUF inference, so STT offload would require a different engine.
- Explore value-add features:
  - Automatic airport/facility hotword-overlay switching via GPS location (prototype already exists: `frontend/tools/find_airports.py`).
  - Local flight transcript & audio clip logging for post-flight debriefs.
  - ATIS / AWOS broadcast parsing into structured weather cards.
  - RX (controller) vs. TX (ownship PTT) speaker separation.

---

## 7. Risks, Mitigations & Open Questions

### Key Technical & Operational Risks

| Risk | Impact | Mitigation |
| :--- | :--- | :--- |
| **Alternator Whine & Audio Clipping** | Garbled audio degrades STT accuracy and causes missed clearances | Use Kopul GLI-35 ground loop isolator; add inline attenuator if intercom output overdrives USB line-in. |
| **Headset Impedance Drop / Audio Loss** | Compromises primary pilot radio reception (safety hazard) | Use passive aviation-specific inline tap (Wirenest adapter) verified during ground run; device failure must leave headset circuit intact. |
| **Cockpit USB-C PD Under-Powering** | Pi 5 throttles CPU or reboots if port only supplies 5V/3A (15W) | Test exact aircraft USB-C PD negotiation profile early; keep 12V/24V-to-USB-C PD (30W–45W) buck converter as backup. |
| **Acoustic Domain Shift (LiveATC vs. Headset)** | LiveATC ground receivers differ from cockpit intercom + engine noise | Fine-tune LoRA with real headset-tap recordings in Milestone 3 after initial LiveATC PoC. |
| **Thermal Throttling & Sunlight Glare** | Screen unreadable in direct sun; Pi throttles in warm cockpit | Require 500+ nit display with glare hood; pair Pi 5 Active Cooler with ventilated enclosure. |
| **Sudden Avionics Master Power-Off** | SD card filesystem corruption on abrupt power loss | Configure read-only root filesystem (overlayFS) or add a compact supercapacitor/UPS graceful shutdown circuit. |
| **Pilot Over-Reliance on Captions** | Transcription errors (e.g., wrong digit) acted upon without verification | Position strictly as secondary aid; enforce high-contrast disclaimers and zero-transposition PoC gate. |
| **Hotword vocabulary quality** | Irrelevant or stale hotwords degrade greedy decoding (measured: filler vocabulary added trie noise; the runtime cannot cap list size but quality is the limit) | Curated generic lists only (`config/*.txt`); GPS overlays restricted to real airport facilities (heliports excluded by default); Title Case enforced; degeneration guard catches loop failures. |
| **Small-benchmark noise** | 20–28 clip frozen suites swing several WER points run-to-run (MPS nondeterminism) | Dual scoring methodologies (raw + ATC-harmonized), per-clip diffs for config comparisons, and no single-run decisions. |
| **LDC license exposure (historical — resolved in v7)** | v4/v5/v6 artifacts contain LDC94S14A-derived audio/transcripts and are not redistributable | v7 dataset is LDC-free; encumbered releases/artifacts quarantined from distribution; new data sourcing screened for licensing before staging. |

### Open Decisions for Preparation Phase
1. **Cockpit Power Verification:** Confirm whether the target aircraft's built-in USB-C PD port supports **5V/5A (27W)** required for full-power Pi 5 operation.
2. **Headset Connector Type:** Confirm all target seats use dual-plug **PJ-055/PJ-068** (vs. LEMO 6-pin powered connectors requiring a different tap).
3. **Display Size & Mounting (Resolved 2026-12-16):** Selected a **tethered 5-inch landscape HDMI capacitive touchscreen** so the Pi 5 + Stratux radio box can sit tucked aside near a window while only the compact display mounts up front ([frontend/REQUIREMENTS.md](frontend/REQUIREMENTS.md) Q15).
4. **UI Framework (Resolved):** **Flutter (`flutter-pi`)** selected over PyQt6 and Chromium `--kiosk` so macOS dev and Pi ARM64 deployment share one codebase ([frontend/REQUIREMENTS.md](frontend/REQUIREMENTS.md) §1–§2).
