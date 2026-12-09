# Product Requirements Document (PRD): ATCaption

**Project:** ATCaption — Cockpit Live ATC Radio Transcriber  
**Status:** Brainstorming / Preparation  
**Target Platform:** Raspberry Pi 5 (Desktop-First PoC on Apple Silicon MacBook M5)  
**Target Budget:** $250 – $500 USD  
**Related Docs:** [README.md](README.md) | [LiveATC Data Harnessing Eng Doc](docs/liveatc-data-harnessing.md)  
**Last Updated:** 2026-12-07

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

### 2.1 Audio Capture & Squelch Gating (VAD)
- Continuously sample mono audio at **16 kHz** from the USB audio interface fed by the headset tap.
- Run **Silero VAD (ONNX)** continuously on incoming audio to wake transcription only when speech breaks squelch.
- Suppress background cockpit noise, static bursts, and stuck-mic conditions (`MAX_CLIP_SEC = 15.0`) to prevent Whisper silence hallucinations and reduce CPU heat/power draw.
- Segment single radio transmissions cleanly (separating controller calls from pilot readbacks using tuned silence boundaries) and preserve leading audio padding so initial callsign syllables are not clipped.

### 2.2 Real-Time Offline Speech-to-Text (STT)
- Transcribe short ATC bursts (typically **2–6 seconds**) locally using **`whisper.cpp`** with an aviation-adapted **`whisper-small.en`** model (custom US FAA LoRA merged and quantized to **`Q5_1`**).
- Support configurable **`--initial-prompt`** context strings injected per flight/region containing local airport names, ATC facilities, fixes, standard clearances, and the ownship tail number (e.g., `N532SL, Palo Alto Tower, San Martin, NorCal Approach, ...`).
- Standardize transcript output to **numeric digits** (`270`, `29.92`, `135.15`, `1200`) rather than spelled-out words for instant cockpit scanability.

### 2.3 Entity Highlighting & Optional LLM Parsing
- **MVP (Whisper-Only Pipeline):** Use zero-overhead Python **regular expressions (`regex`)** to detect and color-highlight high-priority items in real time:
  - Ownship callsign / tail number
  - Altitudes & flight levels
  - Headings & runway assignments
  - Squawk codes
  - Radio frequencies & altimeter settings
  - Key clearance verbs (`cleared to land`, `cleared for takeoff`, `hold short`, `maintain`)
- **Future Optional Stage (Local LLM Parsing):** Run a compact 3B quantized LLM (e.g., **Qwen 2.5 3B**, **Llama 3.2 3B**, or **Phi-4-mini** via Ollama / `llama.cpp`) to correct residual phonetic errors and structure messy transcripts into scannable flight strips (e.g., `CLEARED TO LAND | RWY 27L | WIND 250@8`).

### 2.4 Cockpit Display UI
- Full-screen, distraction-free kiosk interface (`PyQt6` / `Tkinter` or Chromium `--kiosk` web UI) sized for a 5-inch to 7-inch cockpit screen (500+ nits recommended for sunlight legibility).
- Large, high-contrast typography with color-coded badges/highlights for callsigns and numeric clearances.
- Scrolling reverse-chronological feed of recent transmissions with timestamps.
- Day / Night high-contrast display modes.
- Minimal touch controls suitable for turbulence: airport/tail-number `--initial-prompt` profile switcher, clear screen, and pause/mute capture.

---

## 3. Hardware Architecture & Choices

### 3.1 Compute Platform Selection
- **Selected Platform:** **Raspberry Pi 5 (8GB)** with **Raspberry Pi 5 Active Cooler**.
  - Fits the user's Raspberry Pi ecosystem preference and $250–$500 budget.
  - Powers directly from a cockpit **5V/5A (27W) USB-C PD** port without trigger cables or barrel adapters.
  - *Fallback Power Option:* For aircraft equipped only with 14V/28V DC accessory sockets instead of USB-C PD, use a wide-input **12V/24V-to-USB-C PD buck converter (30W–45W)**.
- **Evaluated Alternative (Not Selected):** **NVIDIA Jetson Orin Nano Super Developer Kit** (67 TOPS, configurable 7W/15W/25W power modes; supports `faster-whisper` on GPU). Provides lower latency for heavy AI stacks, but exits the Raspberry Pi ecosystem and increases power/adapter complexity.

### 3.2 Compute & AI Acceleration Trade-Off (Pi 5 CPU vs. AI HAT+ 2)
For short **5-second ATC radio calls**, Whisper's text decoder runs sequentially token-by-token, making CPU execution on Pi 5 fast enough without dedicated NPU hardware unless a local LLM runs concurrently.

| Metric (5s ATC Clip) | Raspberry Pi 5 CPU (`whisper.cpp`) | Pi 5 + AI HAT+ 2 (Hailo-10H NPU, 40 TOPS / 8GB RAM) |
| :--- | :--- | :--- |
| **Whisper-Base (5s clip)** | **~0.5 – 1.0 sec** | **~0.2 – 0.4 sec** |
| **Whisper-Small (5s clip)** | **~1.5 – 2.5 sec** | **~0.6 – 1.0 sec** |
| **Model Load Time** | **~0.5 – 1.5 sec** (stays warm in RAM) | **~3.9 sec** (Base) / **~11.9 sec** (Small) |
| **CPU Load During Audio** | High (**60%–90%** across 4 cores) | Low (**<15%**; NPU handles math) |
| **Power Draw** | **~8W – 11W** under burst load | **~10W – 13W** (adds ~2.5W for NPU) |

- **MVP Decision:** **Defer the Raspberry Pi AI HAT+ 2 (~$200)** for the Whisper-only MVP. Running `whisper.cpp` (`Q5_1`) on the Pi 5 CPU meets real-time needs while saving ~$200 and reducing power draw.
- **Upgrade Path:** Add **AI HAT+ 2 (Hailo-10H with 8GB dedicated RAM)** in a later milestone if enabling concurrent local LLM flight-strip parsing. *(Note: Avoid older Hailo-8L / Hailo-8 HATs, which only accelerate vision models.)*

### 3.3 Audio Signal Chain (Pilot Headset Tap)
To capture clean VHF radio audio without alternator whine, clipping, or panel impedance mismatch:
1. **Headset Splitter:** **Wirenest Aviation Headset Audio Recording 3.5mm Adapter** — sits inline between dual-plug GA headset plugs (**PJ-055 / PJ-068**) and the panel jack without causing impedance drops.
2. **Noise Isolation:** **Kopul GLI-35 Ground Loop Isolator** — strips alternator/avionics hum; add an inline attenuator cable if intercom output levels clip the ADC.
3. **USB Audio Interface:** **StarTech.com USB Stereo Audio Adapter** — converts 3.5mm analog line-in to USB digital audio for the Pi 5.

### 3.4 Cockpit Display
- **Selected Display:** **Waveshare 7-inch DSI Capacitive Touch Display** (500+ nits recommended across 5"–7" form factors for glare resistance).
- Connects directly via the Pi 5 **MIPI DSI ribbon cable** for both video and power, freeing USB ports for audio and peripherals.

### 3.5 Estimated Bill of Materials (BOM)

| Component | MVP (Whisper-Only) | Expanded (+ AI HAT+ 2) | Notes |
| :--- | :---: | :---: | :--- |
| Raspberry Pi 5 (8GB) + Active Cooler | Included | Included | Core compute & thermal management |
| Waveshare 7" DSI Capacitive Touch Display | Included | Included | MIPI DSI video + power |
| Wirenest Aviation 3.5mm Recording Adapter | Included | Included | Inline PJ-055/PJ-068 tap |
| Kopul GLI-35 Ground Loop Isolator | Included | Included | Strips alternator/avionics hum |
| StarTech.com USB Stereo Audio Adapter | Included | Included | Analog 3.5mm to USB capture |
| MicroSD Card, DSI/USB-C Cables, Case/Mount | Included | Included | High-endurance SD + USB-C PD cable |
| Raspberry Pi AI HAT+ 2 (Hailo-10H, 8GB) | *Deferred* | Included (~$200) | Required only for concurrent LLM / NPU offload |
| **Estimated Total** | **~$235 – $280** | **~$435 – $480** | Within $250 – $500 target budget |

---

## 4. Software Architecture, Model & Data Strategy

### 4.1 End-to-End Runtime Pipeline

```mermaid
flowchart LR
    A["Headset Tap (3.5mm)"] --> B["Kopul GLI-35 Isolator"]
    B --> C["StarTech USB Audio (16kHz Mono)"]
    C --> D["Silero VAD (ONNX CPU)"]
    D -->|"Speech Segment (0.6s-15s)"| E["whisper.cpp (small.en LoRA Q5_1)"]
    E -->|"Raw Transcript"| F["Python Regex Highlighter"]
    F -.->|"Optional Future Stage"| G["Local 3B LLM (Qwen/Llama/Phi)"]
    F --> H["Cockpit Kiosk UI (PyQt6 / Chromium)"]
    G -.-> H
```

### 4.2 Runtime Software Stack
- **Operating System:** Raspberry Pi OS 64-bit (Debian-based).
- **Voice Activity Detection:** **Silero VAD (ONNX CPU)** tuned for VHF aviation radio characteristics:
  - `SAMPLE_RATE = 16000` (16 kHz mono)
  - `VAD_THRESHOLD = 0.45` (sensitive enough to catch clipped/weak transmissions)
  - `MIN_SPEECH_MS = 600` (ignore brief squelch pops/clicks < 0.6s)
  - `MIN_SILENCE_MS = 350` (split controller calls vs. pilot readbacks cleanly)
  - `SPEECH_PAD_MS = 180` (preserve initial callsign syllables)
  - `MAX_CLIP_SEC = 15.0` (drop abnormal stuck-mic or long static bursts)
- **Speech-to-Text Engine:** **`whisper.cpp`** executing the merged LoRA model quantized to GGML **`Q5_1`** (~190 MB footprint, resident warm in RAM).
- **Post-Processing:** Python `regex` matcher for tail numbers, altitudes, headings, runways, squawks, and frequencies.
- **Display UI:** Full-screen kiosk application using **PyQt6 / Tkinter** or **Chromium `--kiosk`** serving a local web UI.

### 4.3 Model Selection & LoRA Fine-Tuning Strategy
- **Base Model:** **`openai/whisper-small.en`** (~242M parameters). `base.en` serves as a lower-latency fallback if needed.
- **Reference Open-Source ATC Checkpoints:**
  - `jeffreysuu/whisper-atc-finetuned` — fine-tuned on US FAA LiveATC feeds (SFO/JFK/IAH); recommended **teacher model** for auto-labeling US training clips.
  - `cody-li/ft_wspr_sm_jt_64_128_fold1` — reference `whisper-small.en` LoRA architecture (`r=64`, `alpha=128`).
  - `jacktol/whisper-medium.en-fine-tuned-for-ATC` & `jacktol/whisper-large-v3-finetuned-for-ATC` — strong general ATC models, though skewed toward European/ICAO phraseology.
- **Training Workflow (Apple Silicon MacBook M5, 64GB Unified Memory):**
  - Train standard **FP32 LoRA** with Hugging Face `peft` on PyTorch **MPS** (~4–8 GB RAM usage, `dataloader_num_workers=0`).
  - *Important:* Skip NVIDIA-only `bitsandbytes` QLoRA.
  - Expected training time: **~15–30 minutes** for a 5-hour dataset.
  - Merge LoRA adapters directly into the base weights via `merge_and_unload()` (**zero runtime latency penalty**), then convert to `whisper.cpp` GGML format and quantize to **`Q5_1`**.

### 4.4 Dataset Strategy & Formatting Rules
- **Data Sourcing:**
  - Download local US FAA archived MP3s from **LiveATC.net** covering target airports and approach facilities.
  - *Why not public corpora alone:* Pure US FAA datasets like **ATC0 (`LDC94S14A`)** require an LDC license, while free Hugging Face datasets (`jacktol/ATC-ASR-Dataset` [8,120 rows], superseding `jacktol/atc-dataset` [14,795 rows]) come primarily from European/international airspace (UWB-ATCC + ATCO2).
- **Volume Targets:**
  - **Minimum Viable Adaptation (PoC):** **1.5 – 3 hours** (~1,000 – 2,500 clips of 3–6 seconds each).
  - **Recommended Sweet Spot:** **5 – 10 hours** (~3,500 – 8,000 clips).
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
  - **Single Transmissions Only:** Each `.wav` clip must represent a **single radio transmission** (one PTT key-up, ~2–8s), not a multi-turn conversation, matching Silero VAD segmentation in live cockpit operation.
  - **No Timestamps:** Omit timestamps from `transcription`; Whisper trains with `<|notimestamps|>` by default.
  - **Text Normalization:** Standardize on digits (`270`, `29.92`, `135.15`), keep US callsigns/fixes consistent, and strip non-speech bracket tags such as `[static]`.

---

## 5. Proof of Concept (PoC) Plan — Desktop-First Validation

### Objective
Validate US FAA transcription quality and latency on a **MacBook M5** using the **exact quantized `Q5_1` `whisper.cpp` weights** intended for the Raspberry Pi 5 *before* purchasing hardware or building the UI.

### Execution Phases
1. **Phase 1 — Collect & Prepare Dataset:**
   - Download 1–2+ hours of local US LiveATC archive MP3s for training, plus audio from a **separate recording day/session** for the 15% held-out test split.
   - Run the Silero VAD + `faster-whisper` auto-labeling pipeline to generate 16 kHz WAV clips and `metadata.csv`.
   - Audit and normalize transcripts (consistent digits, verified callsigns, no bracket tags).
2. **Phase 2 — Establish Baselines:**
   - Quantize vanilla `openai/whisper-small.en` to `Q5_1` and benchmark on the separate-day held-out test set.
   - Optionally benchmark existing checkpoints (`jeffreysuu/whisper-atc-finetuned`, `cody-li/ft_wspr_sm_jt_64_128_fold1`) for comparison.
3. **Phase 3 — Train, Merge & Quantize LoRA:**
   - Fine-tune `openai/whisper-small.en` via FP32 LoRA (`peft`) on PyTorch MPS.
   - Merge adapters (`merge_and_unload()`) and convert/quantize to `whisper.cpp` GGML **`Q5_1`** (~190 MB).
4. **Phase 4 — End-to-End Streaming Replay:**
   - Feed held-out unsegmented LiveATC recordings through the live Silero VAD -> `whisper.cpp` (`Q5_1`) pipeline with `--initial-prompt` to simulate real cockpit segmentation and latency.

### PoC Go / No-Go Exit Criteria
The PoC passes and unlocks UI + hardware investment only if all criteria are met on the **separate-day held-out test set**:
- **Callsign Recognition Accuracy:** **> 85%** on US GA/commercial callsigns.
- **Numeric Integrity:** **Zero digit transpositions** on critical clearance numbers (altitudes, headings, squawk codes, runways, frequencies, altimeter settings).
- **Silence / Static Gating:** **Zero silence or static hallucinations** when gated by Silero VAD.
- **Usability:** Transcript readability and latency validate proceeding to UI and Raspberry Pi 5 hardware build.

---

## 6. Future Milestone Plans (Roadmap)

### Milestone 0 — Desktop PoC & Model Validation
- Build LiveATC dataset slicing/auto-labeling scripts, train `whisper-small.en` LoRA on MacBook M5, quantize to `Q5_1`, and pass all PoC Go/No-Go exit criteria.

### Milestone 1 — Desktop Live-Caption UI & Regex Parser
- Build the high-contrast cockpit kiosk UI (`PyQt6` or Chromium `--kiosk` web app) on macOS.
- Implement Python `regex` entity highlighting for tail numbers, altitudes, headings, runways, squawks, and frequencies.
- Add configurable airport/callsign `--initial-prompt` profiles and day/night themes; test against live and archived LiveATC streams.

### Milestone 2 — Raspberry Pi 5 Hardware Bring-Up & Ground Test
- Procure and assemble the MVP BOM: Raspberry Pi 5 (8GB) + Active Cooler, Waveshare 7" DSI display, Wirenest 3.5mm adapter, Kopul GLI-35 isolator, and StarTech USB audio adapter.
- Port the Silero VAD + `whisper.cpp` (`Q5_1`) + UI stack to Raspberry Pi OS 64-bit.
- Verify on-device performance targets: **~1.5–2.5s** transcription per 5s clip, thermal stability under sustained load, and clean 5V/5A USB-C PD power behavior.
- Conduct in-aircraft **ground engine-run test** to verify zero alternator whine, zero audio clipping, and zero headset impedance/volume degradation.

### Milestone 3 — Cockpit Enclosure, Flight Testing & Real-Audio Fine-Tuning
- Design/build a compact cockpit-mountable enclosure with passive/active cooling airflow and a sunlight glare hood.
- Record real in-flight headset-tap audio (with pilot consent/safety pilot) and expand the LoRA training dataset to **5–10 hours** to adapt to genuine cockpit intercom acoustics and engine noise.
- Iterate on typography, contrast, and touch ergonomics based on VFR/IFR flight-test feedback.

### Milestone 4 — Optional AI HAT+ 2 & Smart Cockpit Extensions
- Evaluate adding the **Raspberry Pi AI HAT+ 2 (Hailo-10H)** to offload Whisper (<15% CPU, <1s latency) and run a concurrent 3B quantized LLM (**Qwen 2.5 3B / Llama 3.2 3B / Phi-4-mini**) for structured flight strips and phonetic error correction.
- Explore value-add features:
  - Automatic airport/facility `--initial-prompt` switching via GPS location.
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

### Open Decisions for Preparation Phase
1. **Cockpit Power Verification:** Confirm whether the target aircraft's built-in USB-C PD port supports **5V/5A (27W)** required for full-power Pi 5 operation.
2. **Headset Connector Type:** Confirm all target seats use dual-plug **PJ-055/PJ-068** (vs. LEMO 6-pin powered connectors requiring a different tap).
3. **Display Size & Mounting:** Select **5-inch vs. 7-inch** DSI screen based on yoke/panel/glareshield clearance.
4. **UI Framework:** Choose between **PyQt6** (native lightweight rendering, low RAM) and **Chromium `--kiosk`** (fast web styling/prototyping).
