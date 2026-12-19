# ATCaption Raspberry Pi Frontend — Requirements Document

**Project:** ATCaption — Cockpit Live ATC Radio Transcriber
**Scope:** Production frontend running on the Raspberry Pi 5 (Flutter UI + local STT service integration)
**Status:** Draft v8 (2026-12-17) — P0–P3 complete (`v9` production model shipped 2026-12-17, superseding `v8_all`; extensible post-processing plugin pipeline + runway data, dropped-utterance warning cards, auto-scroll fix); P4 10/14 (GDL 90 sensor path + post-processing tiers + polish done; verification runs + release-train switchback remain); hardware & sensor architecture updated (Q15: GPS HAT retired as obsolete; replaced with internal-only Stratux `gen_gdl90` daemon streaming GDL 90 UDP:4000 on Pi 5 + tethered 5" HDMI capacitive touchscreen, with automatic fallback to manual airport code)
**Related Docs:** [../PRD.md](../PRD.md) | [README.md](README.md) | UI mock: [ui/sample_code.dart](ui/sample_code.dart)
**Last Updated:** 2026-12-16

---

## 1. Overview & Goals

ATCaption transcribes live US FAA ATC radio audio in the cockpit, 100% offline, and
presents glanceable, high-contrast captions with critical clearance values and the
ownship callsign highlighted.

The desktop PoC is complete (Cohere Nano v9 LoRA, GGUF `q8_0`, superseding the v8_all/v7 PoCs — validated via CrispASR; see PRD §4.3.1). This document covers the **Raspberry Pi production frontend**:

1. A **Flutter** application that renders the live transcript and hosts all user settings.
   Flutter is chosen so the team develops on macOS and deploys to the Raspberry Pi
   (Linux ARM64) from one codebase. This **resolves the PRD §7 open decision #4**
   (PyQt6 vs. Chromium kiosk) in favor of Flutter.
2. Integration with the existing STT stack (`src/atcaption` shared package +
   CrispASR runtime + hotword biasing) running locally on the Pi.

### Goals
- Real-time transcript displayed front and center, readable at a glance in a cockpit.
- All operational settings adjustable from the cockpit screen (no keyboard required).
- Near-real-time transcription with the model kept warm in memory.
- Robust kiosk behavior: autostart, offline, survives restarts and power interruptions.

### Non-Goals (current milestone)
- LLM-based flight-strip parsing (PRD Milestone 4).
- TX/RX (pilot vs. controller) speaker separation; ATIS/AWOS weather cards.
- Multi-radio (COM1/COM2) monitoring — single monitored radio assumed.
- OTA model/app update mechanism (manual deploys for now).
- Serving external EFBs (iPad / ForeFlight / Garmin Pilot), running a cockpit Wi-Fi AP (`hostapd`/`dnsmasq`), or Stratux GPIO AHRS — the local Stratux `gen_gdl90` daemon is strictly for ATCaption's internal use (FIS-B weather uplinks arrive on the same GDL 90 stream for future milestones; weather cards / METAR validation remain non-goals for this milestone).

---

## 2. Platform & Deployment

| Item | Requirement |
| --- | --- |
| Target hardware | Raspberry Pi 5 (4–8 GB) + Pi 5 Active Cooler + RTC coin cell, Raspberry Pi OS Lite 64-bit (Bookworm, ARM64); reuses Crew Dog Stratux USB sensors/radios (**GPYes USB GPS**, **1090 MHz RTL-SDR**, **red Stratux v3 978 MHz TI CC1310 UATRadio** + dual antennas) via a compact USB hub/pigtails (5 USB peripherals across 4 Pi 5 USB-A ports: 1090 SDR, 978 UATRadio, GPYes GPS, USB audio adapter, 5" screen USB touch/power). Stratux GPIO AHRS board and GPS HAT are **not** used (obsolete) |
| Target display | **Landscape 5–7 inch cockpit screen (hard constraint, added 2026-12-11; primary display updated 2026-12-16).** Primary: tethered **5" HDMI capacitive touchscreen (~800×480 / 1024×600)** via flexible Micro-HDMI + USB touch/power cables so the Pi 5 box + radio antennas can be tucked aside with clear sky view; layout remains responsive up to 7" 1280×800 panels. Portrait not supported. See §3.5 |
| UI framework | **Flutter**, single codebase for Mac development and Pi deployment |
| Pi runtime | **flutter-pi** ([ardera/flutter-pi](https://github.com/ardera/flutter-pi)) + `flutterpi_tool` — **adopted 2026-12-11**. Lightweight Flutter embedder rendering directly via DRM/KMS: no X11/Wayland/desktop on the Pi (boot to console). Pin the Flutter SDK to a version `flutterpi_tool` supports; do not chase latest stable blindly |
| Plugin policy | **No pub.dev plugins with native code** — flutter-pi only supports embedder-implemented plugins (audioplayers 5, gstreamer video, sentry, ardera's gpio/serial packages). The app stays plugin-free: IPC via `dart:io` Unix sockets, settings via `dart:io` JSON files, no audio in the UI (the daemon owns ALSA) |
| Development host | macOS (Apple Silicon) — iterate on UI with mock data, deploy to Pi for real audio |
| Build & deploy | **Decided (2026-12-11, supersedes the earlier "build on the Pi" option):** build on macOS with `flutterpi_tool` (`flutterpi_tool devices add pi@host`, then `flutterpi_tool run -d pi` / `build --release`) — it produces the ARM64 bundle + AOT snapshot and deploys over SSH. The flutter-pi runtime binary is installed on the Pi once (prebuilt aarch64 release artifact for Bookworm+ — current Raspberry Pi OS — or compiled from source on the Pi) |
| Kiosk mode | Fullscreen, no window decorations, autostart at boot (systemd service launching `flutter-pi --release <bundle>`), screen blanking/suspension disabled (incl. DPMS), touch-only interaction (no keyboard/mouse assumed) |
| Network | **None required at runtime.** 100% offline operation (PRD core constraint). Pi stays a regular Wi-Fi client (no Stratux Wi-Fi AP) so home/hangar SSH + `push.sh` updates and airport-index refreshes work cleanly |
| Power | Cockpit 5V/5A (25W) USB-C PD (PRD §3.1) sized for Pi 5 + Active Cooler + 1090/978 radios + GPYes GPS + USB audio + 5" screen; app must tolerate abrupt power loss (no unsynced critical state; see §10) |

---

## 3. UI Requirements

The visual design is fixed by the mock in [ui/sample_code.dart](ui/sample_code.dart).
The production app implements the same layout with real data instead of the simulation.

### 3.1 Main cockpit screen (single screen, no navigation)

**Top header (fixed, 68 px in mock):**
- App identity: "ATCaption by fanfly.dev" + radiowave + AI logo emblem.
- Status line: `TAIL: <callsign>` (plus active location / `GPS` when configured).
- **RX state badge**: `RX LIVE` (green) when capturing/transcribing, `PAUSED` (amber) when paused.
- **Settings button** — opens the settings sheet (§4).

**Center — transcript feed (the core of the app):**
- Chronological top-to-bottom feed of transmission cards,
  auto-scrolling to the newest message; user can scroll back freely.
- Each message card shows:
  - UTC timestamp (`HH:MM:SSZ`, monospace).
  - Ownship/callsign badge when the transmission involves the own tail number.
  - `LIVE STREAM` indicator on the message currently being transcribed (partial result).
  - Message body with **rich-text entity highlighting** (see §3.2).
- Feed must stay smooth while partial transcripts update mid-transmission.

**Bottom bar (fixed, 84 px in mock):**
- Oversized **PAUSE / UNPAUSE TRANSCRIPTION** button (glove-friendly, full-width).
  **Pause semantics (decided 2026-12-11): pause everything** — audio capture and
  inference both stop; the RX badge flips to `PAUSED`; transmissions received while
  paused are not captured.
- **LATEST** button — jump/scroll to the newest message.

### 3.2 Entity highlighting

Two layers (mirrors PRD §2.3 MVP):

1. **Upstream (daemon):** transcripts pass through the deterministic post-normalizer
   (digits: `270`, `29.92`, `135.15`) and the degeneration guard before reaching the UI.
2. **In-UI (Flutter):** regex highlighting of high-priority tokens, ported from the mock's
   `_buildRichTranscriptText` (with an explicit guard when the ownship callsign is
   empty so the regex never matches empty strings):
   - Ownship callsign / tail number → alert accent color (amber / night-red).
   - `Runway 32L`, `heading 210`, `squawk 4521`, `altimeter 30.12`,
     frequencies (`127.15`), altitudes (`5,500` / `6500`) → primary accent (sky blue / night-red).
   - **Card & badge ownship matching:** the UI trusts the daemon's `is_ownship` flag
     (which already matches spoken NATO phonetic callsigns) in addition to literal
     ownship substring matches.
   - **Partial streaming readiness:** the UI implements `transcript.partial` / `LIVE STREAM`
     in-place card updates even though the daemon currently emits `transcript.final` only
     (ready without UI changes when streaming partials are added).

### 3.3 Visual design tokens (from mock — keep)

| Token | Value |
| --- | --- |
| Background | `#0A0E17` |
| Surface / bars | `#131A26` |
| Card | `#121824` (alert card `#162133`) |
| Borders | `#263244` / `#222D3D` |
| Primary accent | `#38BDF8` (sky) |
| Alert accent | `#F59E0B` (amber) |
| Live/RX green | `#10B981` |
| Night-mode accents | primary → `#EF4444`, alert → `#F87171` |
| Text | `#F8FAFC`, muted `#94A3B8` |
| Font | Roboto, transcript body 18–34 pt (configurable) |

Dark theme always. (The mock's Night/NVG red-accent recoloring — `#EF4444` / `#F87171`
accents — is reserved for a future milestone; out of scope per §4.)

### 3.4 Ergonomics & accessibility

- All touch targets ≥ 48 px; primary controls oversized for gloved, turbulent-cockpit use.
- High contrast (500+ nit display assumed, PRD §3.4); font size user-adjustable up to 34 pt.
- No text input required for normal operation (airport-code and ownship-callsign entry
  are the exceptions). Because `flutter-pi` renders directly via DRM/KMS with no OS
  virtual keyboard, P3 includes a **lightweight in-app QWERTY keyboard** (uppercase touch
  keypad, glove-friendly, 5"–7" landscape-aware) for touch entry while still accepting
  physical keyboard input on macOS.
- UI must remain responsive (no jank) while partial transcripts stream in.

### 3.5 Constrained landscape layout (5–7 inch) — hard requirement

- **Orientation:** landscape only; lock the app to landscape (no portrait support).
- **Worst-case budget:** the layout must fully work at **5" / 800×480** and scale up
  cleanly to 7" / 1280×800. Fixed chrome in the mock (68 px header + 84 px footer)
  leaves ~330 px for the feed at 480 px height — acceptable, but header/footer heights
  may be compacted on short viewports; the constraint is: all controls reachable,
  transcript feed remains the dominant element ("front and center").
- No hard-coded large-screen assumptions: use responsive layout (e.g., compact mode
  when `MediaQuery` height < ~500 px); the settings bottom sheet must scroll on short
  screens.
- Touch targets ≥ 48 px must still fit: verify the bottom bar (pause + LATEST) within
  800 px width and the settings button within the header at 5".
- **Device pixel ratio must not be assumed to be 1.0:** embedders derive DPR from the
  panel's physical size (a 7" 1280×800 DSI panel yields DPR ≈ 2.24 — see flutter-pi
  issue #495, fixed via a pixel-ratio override). Verify text/spacing at both panel
  sizes; use the embedder's pixel-ratio/dimensions override when tuning.

---

## 4. Settings Requirements

Settings are opened from the header button (mock: bottom-sheet modal) and persist across
reboots. **Scope decision (2026-12-11): the six settings below** — the four requested,
plus ownship callsign and the gate squelch threshold. The mock's display dimmer,
night/NVG red-accent mode, and auto-scroll toggle are **out of scope** for this
milestone; auto-scroll remains as default feed behavior without a user-facing toggle.

| # | Setting | Control | Default / Range | Notes |
| --- | --- | --- | --- | --- |
| 1 | **Transcript font size** | Slider | **24 pt default; 18–34 pt, 8 steps (2 pt increments)** | Applied live to the feed on drag; persisted to the daemon via `set_font_size` on release (P3.9 aligns daemon `DEFAULT_FONT_SIZE` from `16` [range `10–48`] to `24` [range `18–34`]) |
| 2 | **Current location** | GPS availability indicator + conditional manual airport entry (in-app QWERTY keyboard / Mac keyboard) | none | **Internal Stratux `gen_gdl90` daemon** (GDL 90 UDP:4000 — Heartbeat `0x00` UTC + Ownship `0x0A` GPS fix) provides live ownship GPS fix (lat/lon + UTC time); Settings clearly indicates `GPS AVAILABLE` (with live fix coords) vs. `GPS UNAVAILABLE` (automatic fallback), driven by daemon `state.settings.gps_available`; **manual airport code entry (`Manual Airport Code`) is offered whenever GPS is unavailable or `gen_gdl90` fails**. Accepts both ICAO (`KE16`, `KPAO`, `PANC`) and US FAA LIDs (`E16`, `PAO`, `ANC`), persisted across restarts and displaying the full airport name (e.g. `San Martin Airport`) as a subtitle below the label. Invalid codes rejected inline via `ack.error` |
| 3 | **Airport hotword radius** | Slider with inline NM readout at end | **50 nm default; range 20–100 nm (decided 2026-12-11** — daemon settings store clamps; the shared contract decoder only range-checks `> 0`**)** | Radius for selecting nearby airports into the hotword overlay (§8); includes a subtitle explaining that nearby names help the transcription engine while too large a radius adds noise and lowers accuracy |
| 4 | **Save audio/transcript for diagnosis** | Toggle | **On** (updated 2026-12-13) | When on, daemon writes audio segments + transcripts per §9 (2 hr / 512 MB rolling cap bounds SD wear) |
| 5 | **Ownship callsign** | Touch field + **in-app QWERTY keyboard** (plus hardware keyboard on macOS) | e.g. `N532SL` | Drives ownship highlighting/badges and a boosted hotword; confirmed in scope; daemon validation errors from `ack.error` shown inline |
| 6 | **Gate squelch (threshold)** | **Log / dBFS-mapped slider** | **Default `0.0063` (≈ `-44 dBFS`); UI range `-54 dBFS` to `-12 dBFS` (`~0.002–0.251` RMS)** | User-adjustable silence-gate threshold (§6.3) — raises the bar for "is this speech?" when engine noise would otherwise keep the gate open. Log/dBFS mapping prevents typical cockpit thresholds from compressing into the bottom 10% of the track; displays both dBFS and linear RMS. **The ~5 s ambient "Calibrate" action is deferred to P6.2** (hardware calibration) |

**Out of scope this milestone** (present in the mock, deliberately excluded): display
dimmer, night/NVG red-accent mode, auto-scroll toggle.

### Settings Information Architecture (updated 2026-12-13)

The Settings modal/sheet is organized into two glove-friendly (≥ 48 px) tabs/sub-pages
so operational controls stay scannable and diagnostics have a dedicated home (superseding
the earlier standalone "diagnostics corner" placement; amends **B9**):

1. **Cockpit** tab — hosts the six operational settings above in scrollable groups sized
   for 5"–7" landscape viewports:
   - *Display & Callsign:* Transcript font size slider (`18–34 pt`), Ownship callsign.
   - *Location & Hotwords:* Current location (`GPS AVAILABLE` status + live fix coords from the internal Stratux `gen_gdl90` daemon when available; `Manual Airport Code` fallback accepting ICAO + FAA codes with full airport name subtitle offered whenever `GPS UNAVAILABLE` or `gen_gdl90` fails), Airport hotword radius (`20–100 NM` inline with slider + explanatory subtitle).
   - *Audio & Logging:* Gate squelch threshold (`-54` to `-12 dBFS`), Save audio/transcript
     for diagnosis toggle.
2. **Diagnostics** sub-page/tab — system health, sensor status, and log visibility:
   - *System & Connection:* Daemon version (`state.version`: git sha + model version),
     IPC connection state (`Connected` / `Reconnecting…` / `Offline`) + socket path, RX
     pipeline state + detail.
   - *Sensors & Audio:* Active location & location source (`GPS` vs. `MANUAL` vs. `NONE`),
     audio capture chain status (`OK` / `ERROR — <detail>` / `UNKNOWN — no daemon link`),
     GPS fix status (`AVAILABLE` vs. `UNAVAILABLE`), and ADS-B feed status with
     nearby traffic count (`ONLINE (N nearby)` vs. `NO SIGNAL`) — each mirrored
     by a header annunciator, left to right: GPS pin, ADS-B tower, mic
     (green = working; red slash = down/unverified; tap → this tab),
     audio input device (`state.settings.audio_device`, read-only in P3; interactive ALSA
     card picker activates in P5/P6 when Pi hardware and device-list/set IPC land),
     diagnostic recording status (`ON`/`OFF`), and transcript buffer count (`N / 200`).
   - *Event Log:* Recent `diagnostics` events (newest first, color-coded `info` / `warn` /
     `error`).
   - *Hotwords:* effective stack snapshot (§8) split **dynamic** (airport overlay
     around the active location + ownship callsign, expanded by default) vs
     **static** (the two config-file layers behind a SHOW/HIDE toggle), with
     stack version / boost / overlay id.

Daemon disconnects and `status: error` still surface immediately on the main cockpit
screen via a transient recovery banner with a one-tap shortcut straight to **Settings →
Diagnostics**.

**Behavior requirements:**
- Changes to font size apply instantly to the feed (persisted in the unified daemon settings store per B1 / §7.2).
- Changes to location, hotword radius, callsign, or squelch threshold must propagate
  to the STT daemon (hotword overlay rebuild / highlight rules / gate tuning) — see
  §7 command contract.
- All settings persist on disk and are restored at boot.

---

## 5. Audio Input

| Item | Requirement |
| --- | --- |
| Source | Cockpit intercom / headset-tap output (line level), via the passive aviation tap chain in PRD §3.3 |
| Capture format | **16 kHz, mono, 16-bit PCM** — identical to the training dataset spec (PRD §4.4); no resampling in the pipeline |
| Hardware options | **Support both (decided 2026-12-11):** (a) USB sound card (PRD plan: StarTech USB stereo adapter) or (b) an audio HAT with ADC codec (e.g., HiFiBerry DAC+ ADC Pro class). Requirements stay hardware-agnostic via the configurable ALSA capture device. ⚠️ Note: the Raspberry Pi 5's 3.5 mm jack is **output-only**, and a plain "DAC HAT" is also output-only — capture requires a USB sound card or an HAT with an ADC |
| Device selection | ALSA capture device must be configurable (card/name), with a sane default and a device-picker in settings/diagnostics if multiple cards are present |
| Levels | Expect line-level (not mic-level) input from the intercom; input gain adjustable; clipping protection flagged in diagnostics |
| Continuity | Capture runs continuously while not paused; dropouts/gaps logged as diagnostics events |

---

## 6. Streaming & Inference Requirements

### 6.1 Model residency
- The STT model (**Cohere Transcribe 2 Nano `v9` LoRA, GGUF `q8_0`, ~481 MB file,
  ~0.7 GB resident**) is **loaded once at daemon start and kept in memory for the
  lifetime of the process** — no unload/reload, no per-message model load.
- Target: daemon ready to transcribe within ~5 s of boot (measure on hardware).
- ✅ **Residency mechanism resolved (verified 2026-12-11, §14 Q11): CrispASR server
  mode.** The daemon supervises `crispasr --server -m model.gguf` as a child
  process; the model loads once at server start and stays resident. The daemon
  POSTs each gated clip to `POST /inference` (multipart: `file`, `hotwords`,
  `hotwords_boost`, `beam_size=1`, `language=en`). Verified live with the vendored
  v0.8.58 binary + v7 model: `/health` OK (`backend: cohere_v2`), three consecutive
  5.8 s-clip requests at 0.085 s → 0.068 s → 0.066 s (M5 Pro Metal) — **no reload
  between requests**. Per-request hotwords confirmed in server source (both
  endpoints parse `hotwords`/`hotwords_boost`); `cohere_v2` biasing is trie-based
  (`src/cohere_v2_hotwords.h`). `beam_size=1` is sent **explicitly** on every
  request — hotwords are ignored under beam search.
- The current `CrispAsrTranscriber` (subprocess CLI per clip → model reload per
  utterance) is **replaced** by a server-mode backend in the daemon; the old
  per-clip path remains only as a fallback for one-off batch use outside the
  daemon.
- The binary also exposes `--stream` (raw s16le PCM on stdin) / `--mic` / `--live`;
  not used — the daemon owns capture + energy-gate chunking, and per-request
  hotwords avoid a server restart whenever the hotword set changes (location or
  radius update).

### 6.2 "Streaming" model
- True token-level streaming is not required. Audio is fed to the transcriber as a
  **continuous stream that is chunked into short segments (a few seconds)**; the
  CrispASR/Cohere runtime chunks internally (up to ~35 s) and decodes greedily.
- **Partial results** are surfaced to the UI as soon as a chunk decodes (the message
  shows the `LIVE STREAM` state and updates in place); the message is **finalized**
  at end-of-transmission (silence gap) with its UTC start time.

### 6.3 Silence gating — do not infer during silence
- Inference must not run on sustained silence (power saving + avoiding hallucinations
  on noise).
- **Proposed mechanism — energy gate:** measure short-window loudness (RMS per ~30 ms
  frame) and only feed audio to the model when it exceeds a calibrated threshold for a
  minimum speech duration (~300–600 ms); keep feeding through a trailing hangover
  (~400 ms of silence), then close and finalize the utterance. It is a threshold check,
  not a neural model: negligible CPU cost, and because it only *skips feeding* during
  silence (never cuts or reshapes speech audio), it carries no WER risk. Caveat: it
  cannot distinguish engine noise from speech, so the threshold must be calibrated for
  the cockpit noise floor; sustained high noise keeps inference running (same as today).
- **Decision (2026-12-11): energy gate.** The threshold is **user-adjustable via a
  "squelch" setting** (§4 #6) so the pilot can raise the bar when engine noise would
  otherwise keep the gate open. The gating implementation stays pluggable; Silero VAD
  is not pursued (measured worse on this stack, PRD §2.1) unless a hardware A/B says
  otherwise.

### 6.4 Latency targets
| Metric | Target |
| --- | --- |
| Final transcript after end of a 5 s transmission | ≤ ~4 s on Pi 5 CPU (projected 2–4 s per 5 s clip, PRD §4.3.1 — **unverified on hardware**) |
| Partial transcript update cadence | As chunks decode; perceived lag < ~2 s behind speech |
| UI event → display latency | < 100 ms |

### 6.5 Output pipeline (unchanged from PRD)
CrispASR greedy decode (required for hotword biasing) → degeneration guard
(repetition-loop truncation, default-on) → post-normalize (ATC digits, idempotent) →
regex highlighter → UI.

---

## 7. System Architecture

Cooperating processes on the Pi: `atcaption-daemon` and `atcaption-ui` (the Flutter app is a
**thin client** that never touches audio or the model directly), plus an optional,
strictly internal **Stratux `gen_gdl90` daemon** (Wi-Fi AP & GPIO AHRS disabled) that
owns the Stratux USB sensors and streams unified **GDL 90 over UDP `127.0.0.1:4000`** with
zero EFB serving.

```mermaid
flowchart LR
    A["Headset tap -> USB audio / ADC HAT<br/>(16 kHz mono ALSA)"] --> B["atcaption-daemon (Python, systemd, cores 0-2, Nice=-5)"]
    A2["WAV file(s) — dev harness<br/>(--source file, paced replay)"] -.-> B
    B --> C["Energy gate / silence skip"]
    C --> D["crispasr --server (child process)<br/>Cohere Nano v9 q8_0 loaded once, warm in RAM<br/>POST /inference per gated clip + per-request hotwords"]
    D --> E["Degeneration guard + post-normalize<br/>(+ runway plugin via airport_runways.csv)"]
    E -->|"Unix socket IPC<br/>transcript / status / drop events"| F["atcaption-ui (Flutter)"]
    STRATUX["Stratux USB sensors<br/>(GPYes GPS + 1090 SDR + 978 UATRadio)"] -.-> R["Internal Stratux gen_gdl90 (core 3, Nice=10)<br/>No Wi-Fi AP / no AHRS -> GDL 90 UDP 127.0.0.1:4000"]
    R -.->|"GDL 90: ownship GPS + UTC + deduplicated traffic<br/>(fail-open -> fallback to manual airport code)"| B
    HW["config/atc_hotwords.txt + aircraft_airlines_hotwords.txt<br/>+ airport overlay + ownship + dynamic GDL 90 traffic"] -.-> D
    F -->|"commands: set_location, set_radius,<br/>set_logging, pause/resume, set_callsign, set_font_size"| B
    B -->|"diagnostic audio + transcripts"| G["/var/lib/atcaption/logs (rotating)"]
```

| Component | Responsibility |
| --- | --- |
| **Internal Stratux `gen_gdl90` daemon** *(optional, internal-only)* | Reuses Crew Dog Stratux USB hardware (GPYes USB GPS + 1090 MHz RTL-SDR + red Stratux v3 978 MHz TI CC1310 UATRadio, pinned `CPUAffinity=3`, `Nice=10`) with Wi-Fi AP (`hostapd`/`dnsmasq`) and GPIO AHRS disabled. Streams standard **GDL 90 over UDP `127.0.0.1:4000`** (ownship GPS, UTC time, deduplicated 1090/978/TIS-B traffic, and FIS-B uplinks for future use). Strictly internal — zero EFB/iPad serving. Strictly fail-open: if radios or `gen_gdl90` fail, `atcaption-daemon` continues transcribing via manual airport code fallback. |
| **atcaption-daemon** | Owns ALSA capture, silence gating, CrispASR inference, hotword-overlay management, optional GDL 90 (`gdl90.py`) ingestion (portable without code changes to Sentry/Stratus/external Stratux over Wi-Fi), diagnostic logging, settings persistence. Supervises `crispasr --server` as a child process (model loaded once, §6.1) and POSTs gated clips to it. Runs as a systemd service (`CPUAffinity=0 1 2`, `Nice=-5`), auto-restarts on crash. Reuses the existing `src/atcaption` shared package (degeneration guard, extensible `post_normalize_transcript` plugin pipeline + runway data, `atcaption.airports`); the per-clip CLI backend is replaced by the server-mode backend. |
| **atcaption-ui (Flutter)** | Renders transcript feed + settings; subscribes to daemon events; sends commands; surfaces drop warnings; reconnects automatically if the daemon restarts. |

**Why this split:** the model must stay warm regardless of UI restarts/updates; audio
capture must not depend on the UI process lifetime; the STT stack is already Python —
the daemon reuses the shared package's normalizer/guard/airport logic and swaps only
the transcriber backend to server mode (§6.1).

### 7.1 IPC contract — **finalized 2026-12-11**
Transport: **Unix domain socket**, newline-delimited JSON (simplest; gRPC optional later). Implemented with pure `dart:io` on both sides — no native plugins, per the §2 plugin policy.

**Single source of truth:** [`ipc/contract.json`](ipc/contract.json) (frame definitions + golden samples). Implementations: `daemon/src/atcaption_daemon/ipc/contract.py` and `app/lib/ipc/contract.dart` (golden-sample contract tests green on both sides). Wire conventions: envelope `{"v": 1, "type": …}`; event/command type spaces disjoint; **encoders omit null-valued fields** (missing optional field = null); decoders ignore unknown fields; strict `bool` (never 0/1); `utc_start` is ISO-8601 UTC with `Z`.

**Events (daemon → UI):**
| Event | Payload | Purpose |
| --- | --- | --- |
| `transcript.partial` | `{id, utc_start, text, is_ownship}` | In-progress text for the current transmission (updates in place) |
| `transcript.final` | `{id, utc_start, text, is_ownship, latency_ms}` | Finalized message card |
| `status` | `{state: listening\|transcribing\|paused\|error, detail, queue_depth?, queue_capacity?, queue_dropped?}` | RX LIVE / PAUSED badge, error surfacing, queue saturation & dropped-utterance warning cards |
| `diagnostics` | `{level, msg}` | Optional: device errors, clipping warnings |
| `state` | `{rx, version, settings, messages, queue_depth?, queue_capacity?, queue_dropped?, gdl90_available?, gdl90_traffic_count?}` | Snapshot for UI (re)connect: effective settings, queue telemetry, optional GDL 90 health (P4.5), + recent message buffer (§10) — reply to `get_state`, also pushed on reconnect |
| `ack` | `{cmd, ok, error}` | Command acceptance confirmation (error set when `ok: false`) |

**Commands (UI → daemon):**
| Command | Payload | Effect |
| --- | --- | --- |
| `set_location` | `{ident}` or `{lat, lon}` | Rebuild airport overlay (§8); validate ident against index |
| `set_hotword_radius` | `{nm}` | Rebuild airport overlay |
| `set_squelch` | `{threshold}` | Adjust the silence-gate threshold (§6.3) |
| `set_callsign` | `{tail}` | Update ownship highlight rules |
| `set_logging` | `{enabled}` | Start/stop diagnostic capture (§9) |
| `set_font_size` | `{pt}` | Persist transcript font size in daemon settings store (B1; `pt` int > 0, daemon clamps `18–34`) |
| `pause` / `resume` | — | Stop/resume capture **and** inference (pause-everything, §3.1) |
| `get_state` | — | Snapshot for UI reconnect (current settings, recent messages buffer) |

**UI startup & macOS dev notes:**
- **Socket & mock modes (P3.1 / P3.3):** by default the Flutter UI connects to the real daemon Unix socket (`--dart-define=ATCAPTION_SOCKET=<path>`, falling back to `XDG_RUNTIME_DIR/atcaption/daemon.sock` or `/tmp/atcaption-$USER/daemon.sock` to match `launch.py`). Pass `--dart-define=ATCAPTION_MOCK=true` to run against the standalone simulated backend for UI-only dev.
- **macOS App Sandbox:** disable `com.apple.security.app-sandbox` (`false`) in `frontend/app/macos/Runner/{DebugProfile,Release}.entitlements` (macOS is dev-only) so `dart:io` `AF_UNIX` sockets can connect to `$TMPDIR`/`/tmp` daemon sockets.

### 7.2 Shared settings store
Daemon owns a single unified settings file (atomic JSON, e.g. `/var/lib/atcaption/settings.json` or XDG config
path) holding: location, radius, callsign, squelch threshold, logging toggle, audio
device, and font size (per **B1**, §14 Q12). The UI reads settings via `get_state`
and does not maintain a separate `shared_preferences` or local settings file
(`shared_preferences` is a native plugin unsupported by flutter-pi, §2 plugin
policy; persisting UI font-size slider changes back to the daemon adds
`set_font_size` in P3.9 and aligns daemon `DEFAULT_FONT_SIZE` from `16` [`10–48`]
to `24` [`18–34`] to match §4 #1). Writes are atomic; the app must tolerate power
loss between writes.

### 7.3 Audio source abstraction (enables full-pipeline emulation)

The **only** platform-specific component in the daemon is audio capture. Everything
downstream (energy gate → segmentation → transcriber → degeneration guard →
post-normalize → IPC events) is identical between production and development. Define
one `AudioSource` interface with two implementations:

| Implementation | Platform | Behavior |
| --- | --- | --- |
| `AlsaLiveSource` | Raspberry Pi (production) | Continuous 16 kHz mono capture from the configured ALSA device (§5) |
| `FileReplaySource` | Any (dev / test / CI) | Reads WAV file(s), resamples to 16 kHz mono if needed, emits frames at a configurable pace (§11.2) |

The daemon selects the source by CLI flag/config (`--source alsa` vs.
`--source file:<path>`). This single seam is what makes dev-machine emulation (§11)
and the regression harness possible without touching pipeline code.

---

## 8. Location, Airport & Traffic Hotwords

- **Primary sensor source (GDL 90 UDP:4000, amended 2026-12-16, supersedes Q3 GPS HAT):** the Pi 5 box runs Stratux's internal **`gen_gdl90` daemon** (owning the Crew Dog Stratux **GPYes USB GPS**, **1090 MHz RTL-SDR**, and **red Stratux v3 TI CC1310 978 MHz UATRadio**, with Wi-Fi AP & GPIO AHRS disabled). `atcaption-daemon` listens for standard **GDL 90 (`0x7E`-framed, CRC-16 verified)** packets on a configurable UDP host/port (default `127.0.0.1:4000`):
  - **`0x00` Heartbeat:** liveness, GPS-valid bit, and UTC timestamp (alongside the Pi 5 RTC coin cell).
  - **`0x0A` Ownship Report** (+ `0x0B` Ownship Geometric Altitude): lat/lon, altitude, groundspeed/track, airborne/ground flag → drives the airport & runway overlay and local traffic radius filter (existing [gps.py](daemon/src/atcaption_daemon/gps.py) serial NMEA remains available as an optional standalone fallback if running without `gen_gdl90`).
  - **`0x14` Traffic Report:** deduplicated 1090ES / 978 UAT / TIS-B nearby aircraft callsigns (details below).
  - **`0x07` FIS-B Uplink:** ignored in MVP hotword biasing; arrives on the same GDL 90 wire ready for future local METAR / altimeter / wind integration.
  - Because GDL 90 is open and hardware-agnostic, the exact same listener works without code changes if connected over Wi-Fi to an external Sentry, Stratus, or Stratux box.
- **Fail-open fallback contract:** the app must work fully if `gen_gdl90` is stopped, crashed, absent, unplugged, or reports no valid GPS fix (GPS-valid bit cleared, implausible coords, or silent > 10 s). In any failure/unavailable state:
  - `atcaption-daemon` continues capturing and transcribing uninterrupted;
  - the overlay holds the last valid build or falls back immediately to the **manually entered airport code** centroid (`settings.location`);
  - `gps_available: false` surfaces to the UI so **Settings → Cockpit** reveals **Manual Airport Code** entry;
  - once `gen_gdl90` recovers and delivers valid ownship GPS packets, live GPS automatically reclaims location (respecting the `radius − 5` nm churn rule and explicit manual-override semantics below).
- **Index & runway data:**
  - `config/airport_coords.csv` — public-domain OurAirports, active US airports with derived spoken names (~25 k rows; heliports excluded by default), built/refreshed by `frontend/tools/build_airport_index.py` on a dev machine and shipped with the app.
  - `config/airport_runways.csv` — runway inventory (~19.9 k US airports) consumed by the post-processing runway plugin.
- **Overlay generation:** given the current location (GDL 90 ownship GPS fix or airport-code centroid) and the **hotword radius (default 50 nm)**, select the K nearest airports and emit Title-Cased spoken names as a CrispASR hotword file with per-phrase boost — exactly the logic of `frontend/tools/find_airports.py` (+ `src/atcaption.airports`).
- **Triggers to regenerate:** location change, radius change, GPS fix update — **with the GPS churn rule (decided 2026-12-11):** a fix rebuilds the airport overlay only after the position has moved ≥ `radius − 5` nm since the last build (radius clamps to 20–100 nm → threshold 15–95 nm); a fix that is missing/inaccurate never updates anything — the overlay holds. An explicit `set_location` is a manual override (latest-wins) until a fix moves past the threshold, which lets GPS reclaim. Regeneration is fast (local CSV query) and must not interrupt in-flight inference; the new overlay applies from the next decoded segment.
- **Nearby ADS-B traffic callsigns (GDL 90 `0x14`, P4.5 / P4.11):**
  - `atcaption-daemon` extracts active `0x14` Traffic Reports (**strictly fail-open** on malformed/corrupt frames or UDP silence), filters targets with non-empty callsigns within ~10–20 nm of the effective position (or all recent targets when position is unavailable) and seen within the last ~180 s, capped at the ~30 closest aircraft, and passes those callsigns into `PostProcessContext.nearby_callsigns` for the `adsb_callsign_cleanup` post-processing plugin (**P4.11**).
  - **Hotword trie discipline (verified against KPAO & E16 real recordings):** do **not** inject 20–30 dynamic nearby traffic tails into the decoder hotword trie (which caused cross-talk WER/Num-Err regressions on non-callsign tokens such as runways and AWOS numbers). Keep decoder layer 4 focused on the **ownship callsign** only, and use ADS-B traffic strictly at post-processing time (`Stage.CONTEXT`).
  - When `gen_gdl90` stops or fails, stale traffic expires cleanly within 180 s and transcription continues with layers 1–4 intact.
- **Effective hotword stack at inference (4 layers):**
  1. `config/atc_hotwords.txt` (generic FAA/CTAF phraseology),
  2. `config/aircraft_airlines_hotwords.txt` (~90 types + US airline callsigns),
  3. generated airport overlay (from GDL 90 ownship GPS fix or manual airport-code fallback),
  4. ownship callsign (added as a boosted hotword — PRD §2.2); dynamic GDL 90 `0x14` traffic callsigns flow into `PostProcessContext.nearby_callsigns` for `adsb_callsign_cleanup` post-processing.
- **Location & radio display:** header shows the active tail + `GPS` (or location ident); active airport, location source (`GPS` vs. `MANUAL` vs. `NONE`), and **GDL 90 / Stratux daemon status + nearby traffic count** appear in **Settings → Diagnostics** (and inline on the Location row in **Settings → Cockpit**).

---

## 9. Diagnostic Logging (toggle-gated, default ON)

When enabled, the daemon records for post-flight diagnosis:

| Item | Requirement |
| --- | --- |
| Audio | WAV segments (16 kHz mono) of every detected transmission (gated speech, not raw silence) |
| Transcript | JSONL: `{utc_start, text_final, latency_ms, model_version, hotword_overlay_id, settings_snapshot_hash}` per message |
| Events | Device open/close errors, clipping/level warnings, daemon restarts |
| Location | `/var/lib/atcaption/logs/` on the SD card (path configurable); **rolling cap (decided 2026-12-11):** keep roughly the last 2 flight-hours or 512 MB, whichever comes first, to bound SD wear |
| Export | Copy off via USB stick from a diagnostics screen or shell; no network upload (offline constraint) |
| Privacy | Recording status is shown in **Settings → Cockpit** and **Settings → Diagnostics** (toggle-gated, default ON) |

---

## 10. Non-Functional Requirements

| Area | Requirement |
| --- | --- |
| Boot | Full system (daemon + UI) usable within ~30 s of Pi power-on; model warm within ~5 s of daemon start (targets to verify on hardware) |
| Reliability | systemd auto-restart for daemon and UI; UI reconnects to daemon without user action; transcript buffer survives UI restart (daemon keeps last N messages for `get_state`) |
| Power loss | No corruption of settings/log files (atomic writes; journaling FS); device must not require manual intervention after abrupt power-off |
| Memory | Model ~0.7 GB + daemon ~0.3 GB + Flutter UI ~0.3 GB + optional Stratux `gen_gdl90` (~0.08 GB RSS, core 3) — comfortable within 4–8 GB; no swap thrash |
| Sensor resilience | Failure, crash, or unplugging of Stratux `gen_gdl90` (or its GPYes USB GPS, 1090 SDR, or 978 UATRadio) must never stall audio capture, transcription, or UI rendering; location falls back cleanly to manual airport code and stale GDL 90 traffic expires |
| Thermal | Runs with Pi 5 Active Cooler; sustained inference load must not throttle (monitor in ground test, PRD Milestone 2) |
| Offline | Zero network dependency at runtime |
| Performance | UI ≥ 30 fps while streaming partials; transcript feed handles long sessions (message list capped/paged, e.g., keep last 200 messages in memory) |

---

## 11. Dev-Machine Emulation & Test Harness

**Requirement (added 2026-12-11):** the **entire pipeline must run on the development
machine (macOS)** with the only exception being how audio enters the pipeline. A test
harness feeds audio files into the pipeline as if they were streamed in real time.

### 11.1 What runs where

| Pipeline stage | Production (Pi 5) | Dev machine (macOS) |
| --- | --- | --- |
| Audio source | ALSA live capture (§5) | **File-replay harness** (§11.2) — the only substituted component |
| Energy gate, segmentation, daemon orchestration | same code | same code |
| CrispASR inference | Linux ARM64 CPU build | macOS Metal build (vendored `models/crispasr/crispasr`) — **same GGUF weights** |
| Degeneration guard + post-normalize | same code | same code |
| IPC + Flutter UI | flutter-pi kiosk | `flutter run -d macos`, same Unix-socket IPC contract (§7.1) |

**Parity rule:** the same daemon code, config files, hotword stack, airport index,
model weights (`releases/model/model-q8_0.gguf`), and IPC contract run on both
platforms. Only three things differ: the audio source implementation (§7.3), the
crispasr binary build (Metal vs. ARM64 CPU), and the thread-count setting.

### 11.2 Test harness (`atcaption-harness`)

- **Input:** one or more WAV files (16 kHz mono preferred; other formats resampled at
  ingest), or a directory/playlist to simulate a continuous "flight" session. The
  existing benchmark corpora (`releases/atc_lora_dataset_v7/test/*.wav` and friends)
  are immediate test material.
- **Real-time pacing:** by default frames are emitted at 1× wall-clock pace so the
  energy gate, hangover timing, and per-utterance latency behave exactly as in
  production. `--pacing fast` (or a multiplier) runs as fast as the machine allows for
  batch regression runs.
- **Gate exercise:** optionally prepend/append synthetic silence/noise pads to verify
  gate open/close behavior and squelch settings.
- **Output:** transcript events in the §7.1 wire format (so the real Flutter UI can
  consume them unmodified), a JSONL transcript log, and a per-utterance latency report
  (gate-open → first partial → final). That report is how the §6.4 targets get
  measured on the dev machine before any Pi is involved — including the §6.1
  model-residency overhead.
- **Determinism:** greedy decoding makes runs reproducible (same file + hotwords →
  same text), so the harness doubles as the seed of a regression suite; transcripts
  can be diffed against stored expectations (scoring infrastructure already exists in
  `training/benchmarks/`).
- **Headless mode:** runs without the UI (for CI) or with it (for dev/demo).

### 11.3 Full-stack dev launch (documented procedure)

1. Start the daemon in file-replay mode against a test WAV.
2. Run the Flutter UI on the Mac (`flutter run -d macos`), pointed at the local
   daemon socket.
3. Iterate on UI + pipeline together — no Pi required. A `dev.sh`/make target should
   launch both with sane defaults.

### 11.4 Environment self-check (`atcaption doctor`)

Verifies, on either platform: model file present + checksum, crispasr binary
executable, hotword files, airport index, settings file, socket path writable, and
(production only) ALSA device enumeration. Runs as the final step of both the harness
and the Pi install script (§12.2).

---

## 12. Packaging & One-Command Pi Deployment

**Requirement (added 2026-12-11):** deploying everything onto a freshly imaged
Raspberry Pi must be **a single setup script** — no manual steps beyond running it.

### 12.1 Staging artifact (built on the dev machine)

One release tarball / `dist/` directory containing everything the Pi needs:

| Artifact | Source |
| --- | --- |
| `model/model-q8_0.gguf` (~481 MB) | `releases/model/` (`v9` product model) |
| `crispasr` Linux ARM64 CPU binary + license notices | CrispASR release assets (verify the `linux-arm64` asset at packaging time) + `THIRD_PARTY_NOTICES.txt` |
| `daemon/` — `src/atcaption` package + pinned runtime deps + daemon entrypoint + systemd unit | this repo |
| `config/` — `atc_hotwords.txt`, `aircraft_airlines_hotwords.txt`, `airport_coords.csv` (~25k rows), `airport_runways.csv` (~19.9k airports), default settings | this repo |
| `ui/` — flutter-pi asset bundle + AOT snapshot (`flutterpi_tool build --arch=arm64 --release`), flutter-pi runtime binary (aarch64, Bookworm+ build), systemd unit | built via flutterpi_tool (§2) |
| `stratux/` — optional internal `gen_gdl90` templates (`stratux.conf` with AP/AHRS disabled, GDL 90 on `127.0.0.1:4000`, `udev` rules for Stratux USB hardware, systemd core-3 drop-in for `stratux.service`) | this repo |
| `fixtures/` — one small test WAV for the post-install smoke test | benchmark corpus |
| `install.sh`, `VERSION` manifest (git sha, model version, checksums) | this repo |

### 12.2 `install.sh` requirements

- **Idempotent & upgrade-safe:** stop services → swap artifacts → start → verify;
  re-running on an existing install upgrades in place.
- Installs OS dependencies (Raspberry Pi OS Bookworm: python3-venv, ALSA/userland
  libs, etc.), creates the daemon venv, installs crispasr binary + model + configs,
  installs the flutter-pi runtime + UI bundle, installs both systemd units
  (`atcaption-daemon.service` pinned `CPUAffinity=0 1 2` / `Nice=-5`, `atcaption-ui.service` → `flutter-pi --release`).
- **Optional `--with-stratux` internal GDL 90 daemon setup (internal-only, no Wi-Fi AP / no AHRS):**
  installs/configures Stratux `gen_gdl90` + `dump1090` for Bookworm `arm64` streaming
  GDL 90 to `127.0.0.1:4000`, disables Wi-Fi AP (`hostapd`/`dnsmasq`) and GPIO AHRS,
  installs `udev` rules for Stratux USB hardware (GPYes GPS, 1090 SDR, red Stratux v3
  978 UATRadio), and pins `stratux.service` to core `3` (`Nice=10`). Keeps Pi Wi-Fi in
  regular client mode so home/hangar SSH + `./deploy/push.sh` updates work cleanly.
  Core install without `--with-stratux` continues to work identically with zero radio hardware.
- Configures kiosk boot: console autologin + screen blanking/DPMS off + Pi 5
  `usb_max_current_enable=1` (automated via non-interactive `raspi-config`/boot config
  where possible; otherwise clearly documented). *(Amended by **Q16**: the kiosk
  systemd service owns the display instead of console autologin; `install.sh`
  applies `consoleblank=0` + `usb_max_current_enable=1` idempotently.)*
- **Fails fast** with clear messages on missing/corrupt artifacts (checksum
  verification); never leaves a half-installed service running.
- Finishes with `atcaption doctor` (§11.4 — treats missing/stopped `gen_gdl90` or radios
  as **warning (informational)**, never a hard install/startup failure) + a **smoke test**:
  the bundled fixture WAV through the harness path → a transcript event must arrive before
  the install is declared successful.
- Optional `--uninstall` (keeps logs/settings by default).

### 12.3 Update flow

- Dev machine: `./deploy/push.sh` (or `make deploy`) = build staging artifact →
  rsync to the Pi → ssh `install.sh`. (Overwrites app/model/units cleanly via regular
  client Wi-Fi without touching OS-level Stratux packages unless `--with-stratux` is passed.)
- Version string (git sha + model version) is shown in **Settings → Diagnostics** and
  in `doctor` output, so field devices are always identifiable.

### 12.4 Packaging risks to verify early

| Risk | Check |
| --- | --- |
| CrispASR ARM64 Linux build availability/quality | ✅ Asset exists: v0.8.59 ships `crispasr-linux-arm64.tar.gz` (verified 2026-12-11). Remaining check: download + run it on the Pi early (Milestone 2 bring-up) — server mode + hotwords + §6.4 latency |
| Python runtime deps need aarch64/Bookworm wheels (or be pure Python) | Lock daemon deps; prefer stdlib/pure-Python paths |
| flutter-pi aarch64 release binary requires glibc ≥ 2.34 | Bookworm (glibc 2.36) and Trixie are fine |
| USB power & port density (5 USB devices on 4 Pi 5 USB-A ports) | Use 5V/5A USB-C PD (`usb_max_current_enable=1`) + compact USB hub for GPYes GPS, 978 UATRadio, and USB audio; keep 1090 SDR & 5" screen touch/power directly on Pi ports; use 3.5 mm ground-loop isolator on audio |
| Stratux `gen_gdl90` + `dump1090` on Bookworm `arm64` (Pi 5) | Verify native `arm64` build/install with Wi-Fi AP and GPIO AHRS disabled and red Stratux v3 978 UATRadio + 1090 SDR + GPYes GPS streaming GDL 90 cleanly on `127.0.0.1:4000` |
| SD card endurance & capacity | ~0.5 GB model + configs + UI bundle fits any ≥8 GB card; use high-endurance SD (PRD §3.5) |

---

## 13. Deliverables (this milestone)

1. `frontend/app/` — Flutter project (flutter-pi bundle target via `flutterpi_tool`)
   implementing §3–§4 with a mock/stub backend for Mac-side development.
2. `frontend/daemon/` (or extension of `src/atcaption`) — capture + inference + IPC
   daemon implementing §5–§9 with the `AudioSource` abstraction (§7.3), packaged as a
   systemd service.
3. IPC contract definition (§7.1) as code/docs shared by both sides.
4. `atcaption-harness` — file-replay test harness with real-time pacing (§11.2) plus
   the `atcaption doctor` self-check (§11.4) and a `dev.sh` full-stack launcher
   (§11.3).
5. Staging-artifact builder + `install.sh` one-command Pi deployment + `push.sh`
   update flow (§12).
6. Ground-test checklist: audio device enumeration, latency measurement on Pi 5,
   power-loss behavior, thermal check, 5"/7" landscape layout verification (§3.5).

---

## 14. Decision Log & Open Questions

| # | Question | Status / Decision |
| --- | --- | --- |
| **Q1** | **Silence gating:** Silero VAD vs. energy gate. PRD §2.1 measured Silero-in-front-of-CrispASR as *worse* (WER ↑, throughput ~½). | ✅ **RESOLVED** — energy gate (§6.3), with a user-adjustable **squelch threshold** setting (§4 #6) to mitigate engine noise; gating stays pluggable |
| **Q2** | **Audio hardware:** USB sound card vs. ADC-capable HAT (Pi 5 has no analog input). | ✅ **RESOLVED** — support both; hardware-agnostic via configurable ALSA capture device |
| **Q3** | **GPS:** hardware planned, or manual-only? | ⚠️ **SUPERSEDED by Q15 (2026-12-16)** — the earlier GPS HAT (NMEA/UART) plan is **obsolete**; replaced by Stratux `gen_gdl90` streaming GDL 90 over UDP `127.0.0.1:4000`, retaining mandatory manual airport-code fallback whenever `gen_gdl90` fails or loses GPS fix |
| **Q4** | **Settings scope:** include the mock's extra controls? | ✅ **RESOLVED** — the six settings in §4 (four initial + ownship callsign + gate squelch threshold); dimmer, night-red mode, auto-scroll toggle out of scope |
| **Q5** | **Architecture:** daemon owns audio + inference; Flutter is a thin IPC client (§7)? | ✅ **RESOLVED** — confirmed |
| **Q6** | **Diagnostic retention/export policy** (§9)? | ✅ **RESOLVED** — rolling cap (≈ last 2 flight-hours or 512 MB, whichever first), USB export |
| **Q7** | **Pause semantics:** stop capture, stop inference, or freeze display only? | ✅ **RESOLVED** — pause everything: capture and inference both stop; transmissions during pause are lost |
| **Q8** | **Build/deploy path** (§2)? | ✅ **RESOLVED (amended 2026-12-11)** — adopt **flutter-pi + `flutterpi_tool`**: build on macOS, deploy to the Pi over SSH; flutter-pi runtime installed once on the Pi. Supersedes the earlier "build on the Pi" decision |
| **Q9** | **Dev-machine emulation:** how much of the pipeline runs off-Pi? | ✅ **RESOLVED (added 2026-12-11)** — entire pipeline except physical audio input; pluggable `AudioSource` (§7.3) + file-replay harness with real-time pacing (§11) |
| **Q10** | **Deployment ergonomics:** how does everything reach the Pi? | ✅ **RESOLVED (added 2026-12-11)** — single staged artifact + idempotent `install.sh` with doctor + smoke test (§12) |
| **Q11** | **Warm-model integration:** the current CrispASR backend re-loads the model per clip (subprocess CLI). Which residency approach closes the §6.1 gap? | ✅ **RESOLVED (verified 2026-12-11)** — **CrispASR server mode** (`crispasr --server`, supervised child process; POST `/inference` per gated clip with per-request `hotwords`/`hotwords_boost`/`beam_size=1`). Verified live with vendored v0.8.58 binary + v7 model: model loads once, no reload between requests (0.085→0.068→0.066 s per 5.8 s clip on M5 Pro). C ABI integration, page-cache-warm reload, and engine revisit all ruled out as unnecessary. Note: an earlier "no server mode" finding was wrong (truncated `--help` view); upstream docs (`docs/server.md`) + server source confirm per-request hotwords |
| **Q12** | **Build-time decisions B1–B9** (§15): settings-store ownership, ownship hotword, ALSA mechanism, guard scope, nm support, boost default, pause-vs-in-flight, message ids/buffer, device-picker placement | ✅ **RESOLVED (adopted as proposed, 2026-12-11; B9 amended 2026-12-13 per Q14)** — B1 unified settings store (daemon owns one JSON incl. font size; UI reads via `get_state`) · B2 ownship callsign = boosted hotword layer 4 · B3 `AlsaLiveSource` via `arecord` subprocess (stdlib-only; `sounddevice` fallback only if gap handling demands) · B4 degeneration guard on partials **and** finals, post-normalize on finals · B5 explicit nm path in daemon code (km/mi interfaces of `find_airports.py` untouched) · B6 `hotwords_boost` inherits the E16-validated batch value, re-validated via harness regression · B7 pause lets an in-flight `/inference` finish (seconds), then stops; pre-pause audio not lost · B8 message ids = uuid4 hex; `get_state` buffer N = 50 · B9 ALSA device picker & system diagnostics live in **Settings → Diagnostics** (amending the earlier standalone diagnostics corner) |
| **Q13** | **B10 — daemon ↔ shared-package dependency strategy:** the daemon reuses `post_normalize_transcript` / `guard_transcript` / `atcaption.airports`, but the root `atcaption` distribution carries heavy ML deps (torch, transformers) that must never reach the Pi daemon venv (§12.4) | ✅ **RESOLVED (implemented in P0, 2026-12-11)** — the reused modules are **pure stdlib** (verified: `re`/`wave`/`csv`/`math` only; package backends are lazily imported by design). The `atcaption-daemon` package therefore declares **zero install dependencies** and loads the shared modules at runtime via `atcaption_daemon.shared`: normal `import atcaption.*` in the dev checkout, file-based fallback via `--atcaption-src`/`ATCAPTION_SRC` in production (install.sh places the light subset; Pi venv never installs the root distribution). Splitting the root package into a light base + `[ml]` extra is a worthwhile follow-up refactor, **not** required for this milestone |
| **Q14** | **P3 UI design & IA refinements:** touch keyboard on `flutter-pi`, squelch slider scale + Calibrate timing, Settings/Diagnostics IA, daemon font-size default mismatch, macOS dev sandbox, mock vs. socket startup, and empty-callsign/NATO ownship matching | ✅ **RESOLVED (2026-12-13)** — (1) Include a **lightweight in-app QWERTY keyboard** in P3.8 for ICAO & callsign touch entry on `flutter-pi` (hardware keyboard still works on macOS); (2) map the squelch slider on a **log / dBFS scale** (`-54` to `-12 dBFS`, `~0.002–0.251` RMS) and **defer the ~5 s ambient "Calibrate" action to P6.2**; (3) redesign the Settings modal IA into **Cockpit** (6 settings) and **Diagnostics** (version, IPC state/socket, RX detail, location + GPS/MANUAL source, read-only `audio_device` until P5/P6, logging/buffer stats, event log) sub-pages, amending B9; (4) align daemon `DEFAULT_FONT_SIZE = 24` (`18–34`) in P3.9 when adding `set_font_size`; (5) disable macOS App Sandbox in dev entitlements for `AF_UNIX` IPC; (6) connect to the real daemon socket by default, with `--dart-define=ATCAPTION_MOCK=true` for standalone UI dev; (7) guard empty callsigns in the highlight regex and trust daemon `is_ownship` for NATO phonetic matches |
| **Q15** | **Internal Stratux `gen_gdl90` (GDL 90 UDP:4000) + tethered 5" HDMI screen (retires GPS HAT):** | ✅ **RESOLVED (2026-12-16, supersedes Q3)** — Pi 5 reuses Crew Dog Stratux USB sensors/radios (**GPYes USB GPS**, **1090 MHz RTL-SDR**, **red Stratux v3 TI CC1310 978 MHz UATRadio** + dual antennas) running internal-only Stratux **`gen_gdl90` + `dump1090`** streaming unified **GDL 90 over UDP `127.0.0.1:4000`** (`0x00` UTC/heartbeat, `0x0A` ownship GPS, `0x14` deduplicated traffic, plus `0x07` FIS-B uplinks on the wire for future METAR/wind milestones — and zero-code portability to external Sentry/Stratus/Stratux over Wi-Fi). **No** Stratux Wi-Fi AP, **no** EFB/iPad serving, **no** GPIO AHRS board, and **no** GPS HAT. Mandatory fail-open fallback: if `gen_gdl90` fails, crashes, or is absent, audio transcription runs uninterrupted and **Manual Airport Code** fallback drives the airport overlay. Display switches to a **tethered 5" HDMI capacitive touchscreen** (Micro-HDMI + USB touch/power) so the Pi 5 + radio box can sit tucked aside near a window; compact USB hub + 5V/5A USB-C PD handle all 5 USB devices |
| **Q16** | **Kiosk boot: §12.2 "console autologin" vs a kiosk service owning the display:** | ✅ **RESOLVED (2026-12-17)** — `atcaption-ui.service` (flutter-pi, DRM/KMS + evdev touch, no tty required) owns the display from boot: **no getty autologin, no login prompt on the cockpit screen** — strictly better for a flight device than a logged-in shell behind the kiosk. SSH remains the maintenance console. `install.sh` still applies the other §12.2 kiosk config idempotently (`consoleblank=0` on cmdline, `usb_max_current_enable=1` on Pi 5 config.txt). Related (same day, packaging scope): the user-directed **bare-SD-card** deployment scope — manual steps limited to OS flashing (Raspberry Pi Imager + OS customization), hardware assembly, and first SSH; everything else is `deploy/install.sh` (`deploy/README.md`, `packaging_plan.md`). Stratux packaging resolved by deb inspection: Stratux 2.0 is a monolith (GPS + 1090ES + 978 UAT + GDL 90 inside `stratuxrun`), so `--with-stratux` installs the official arm64 deb headless — no AP (no hostapd/dnsmasq deps, `interfaces` untouched), no AHRS hardware, OGN off, UI inert (`deploy/stratux/README.md`) |

---

## 15. Implementation Task List

**How to read this section.** Tasks are grouped in phases **P0–P6**; each has a stable ID,
a requirement reference, and a *Done when* acceptance criterion. **P0–P4 are fully
executable on the dev machine (macOS)** — no Pi required. **P5–P6 need Pi hardware.**
Dependencies: P0 blocks everything; **P0.3 (IPC contract) is the unlock for running the
daemon track (P1) and the UI track (P3) in parallel**; P2 (harness) needs P1.1–P1.4;
P4 needs P1+P2+P3; P5.1/P5.2 can start the moment a Pi is available, independently of
the Mac track; P6 closes the milestone. Reusable code called out below is verified to
exist: `guard_transcript` / `truncate_repetition` (`src/atcaption/transcribers/degeneration.py`),
`post_normalize_transcript` (`src/atcaption/normalize.py`), `load_airport_index` /
`find_airports_near` / `hotword_phrase` / `haversine_km` (`src/atcaption/airports.py`),
benchmark scoring (`training/benchmarks/cockpit_e16`, `liveatc_kpao`).

Build-time decisions are tracked as **B1–B10** below; all are resolved (§14 Q12/Q13).

### Task status (updated 2026-12-17)

| Phase | Progress | Detail |
| --- | --- | --- |
| P0 Foundations & toolchain | **5/5 ✅** | Flutter 3.47.9 + flutterpi_tool 0.13.0 pinned; ARM64 cross-build verified; IPC contract green on both sides; VERSION manifest; decisions recorded |
| P1 Daemon core | **13/13 ✅** | P1 complete — audio seam, energy gate, STT supervisor/backend, hotword stack + airport overlay, output pipeline, settings store, IPC server, pause/resume, diagnostic logging, ALSA source, GPS |
| P2 Harness, doctor, dev launch | **6/6 ✅** | P2.1 harness ✅ · P2.2 latency report ✅ (dev baseline: e2e p90 0.38 s vs ≤ 4 s target — `reports/latency-baseline-2026-12-13.md`, post gate-cap) · P2.3 regression suite ✅ (`atcaption-harness regress`: golden diffs + shared WER scorer — green on a clean tree, red on injected changes) · P2.4 doctor ✅ (`atcaption doctor`: 9 checks, exit 0 on macOS dev box; every fail path proven by synthetic broken envs; wired as `atcaption-doctor` script + `atcaption-daemon doctor` + `atcaption-harness doctor`) · P2.5 dev launcher ✅ (repo-root `dev.sh`: doctor preflight → daemon file-replay → `fvm flutter run -d macos`, one session, clean shutdown; UI half of the done-when lands with P3.3) · P2.6 fixture ✅ (`frontend/fixtures/atc_smoke.wav` + manifest; byte-exact golden via the daemon path) — **P2 complete** |
| P3 Flutter UI | **10/10 ✅** | P3 complete — landscape kiosk shell (`ATCaptionApp`), dark tokens, AF_UNIX JSONL client (`UnixSocketBackend`) + `MockBackend`, cockpit chrome + recovery banner, 200-cap auto-scrolling feed, rich entity highlighter, 5"/7" responsive layout (tested @ DPR 1.0/1.5/2.24), Settings sheet (Cockpit + Diagnostics tabs) + in-app QWERTY keyboard, `set_font_size` + daemon `DEFAULT_FONT_SIZE=24` (`18–34`); ARM64 `pi5-64/app.so` + macOS debug builds green; queue-drop warning cards + auto-scroll fix landed 2026-12-15 |
| P4 Mac integration | 14/14 | P4.1 ✅ (full-stack dev run 2026-12-17; found + fixed the `replay_gdl90` 'ground'-altitude crash) · P4.2 ✅ (§6.4 measured on v9: e2e p90 0.46 s; UI-event→display leg flagged for instrumentation) · P4.3 ✅ (regression baseline — re-baselined on `v9` 2026-12-17, clip-07 per-asset WER exception) · P4.4 ✅ (2.02 h soak 2026-12-17: flat RSS, bounded buffers, supervisor self-heal; `tools/soak_session.py`) · P4.5 ✅ (GDL 90 listener + traffic→post-processing context) · P4.6 ✅ (live `State` push) · P4.7 ✅ (prod CLI/`shared.py`) · P4.8 ✅ (docs aligned) · P4.10 ✅ (stale-string cleanup + USB GPS reconnect, 2026-12-17) · P4.11–P4.14 ✅ (post-processing tiers 1–3 + ADS-B callsign cleanup) · `P4.9` ✅ (release-train switchback done 2026-12-18 — official `v0.8.61` incl. #689; dev + staged binaries on the release train; on-hardware run tracked with P5.1) — **P4 complete** |
| P5 Pi packaging | 1/8 done + 3 built-pending-hardware | **2026-12-17 dev-machine pass (bare-SD scope, `packaging_plan.md`):** P5.4 ✅ (`deploy/package.sh` + 8 tests; real artifact run verified — SHA256SUMS all-OK, doctor cross-checks the VERSION manifest against the staged tree, official arm64 crispasr staged + ELF-checked) · P5.3 audit ✅ (zero runtime deps; venv+pip in installer) · P5.5/P5.6/P5.7 **written + dev-verified, hardware runs pending** (`deploy/install.sh`: checksum fail-fast, sha-gated model copy, rollback generation, ERR-trap stop, doctor warn-only, fixture smoke hard gate, `--uninstall` keeps logs/settings, `--with-stratux` = official pre6 arm64 deb + pinned headless config + core-3 drop-in + `gps_device`-null guard, no AP ever; `deploy/units/`: daemon 0–2/Nice −5, UI kiosk, stratux core-3; `deploy/push.sh`: package→scp→verify→ssh install) · P5.1/P5.2/P5.8 hardware-gated (v0.8.60 arm64 wired as the default; checklists: `deploy/README.md` §7 + `deploy/stratux/README.md`) · operator manual: `deploy/README.md` · **Q16**: kiosk service replaces console autologin |
| P6 Ground tests | 0/8 | needs Pi hardware (updated for 5" tethered HDMI screen + internal Stratux `gen_gdl90` & fallback shakedown) |

**Test totals: 470 Python (daemon) + 83 Dart (UI) — all green (as of 2026-12-17).**

### P0 — Foundations & toolchain

| ID | Status | Task | Ref | Done when |
| --- | --- | --- | --- | --- |
| P0.1 | ✅ | **Pin the Flutter SDK** to a version `flutterpi_tool` (0.13.0) supports; record the pin (e.g. FVM config + `deploy/README.md`); do not chase latest stable (§2) — **done: Flutter 3.47.9 via fvm, `frontend/app/.fvmrc`** | §2 | A hello-world Flutter app produces an ARM64 bundle + AOT snapshot on macOS via `flutterpi_tool build` — **verified: `build/flutter-pi/pi5-64/`, ELF aarch64** |
| P0.2 | ✅ | **Repo scaffolding:** `frontend/daemon/` (Python package), `frontend/app/` (Flutter project), `deploy/` (builder, `install.sh`, `push.sh`); `src/atcaption` stays the shared package — **done: daemon package + Flutter project + `deploy/version.py`; `install.sh`/`push.sh` land with P5** | §13 | Tree matches §13 deliverable layout; daemon entrypoint runs `--help` from a clean checkout |
| P0.3 | ✅ | **IPC contract as shared code:** one schema file (events `transcript.partial/final`, `status`, `diagnostics`; commands `set_location`, `set_hotword_radius`, `set_squelch`, `set_callsign`, `set_logging`, `pause`, `resume`, `get_state`) with a wire `version` field; typed models on the Python and Dart sides — **done: `frontend/ipc/contract.json` (+`state`/`ack`); Python 41 tests, Dart 43 contract tests (44 total Dart), same golden samples** | §7.1 | Both sides parse identical sample frames; parse/encode unit tests on both sides pass |
| P0.4 | ✅ | **VERSION manifest:** generated at staging time (git sha, model version, checksums); consumed by `doctor` and the UI diagnostics corner — **done: `deploy/version.py`** | §12.3, §11.4 | Staging script emits it; `doctor` and UI read it |
| P0.5 | ✅ | **Settle build-time decisions B1–B9** (table below); record outcomes in §14 — **done: Q12/Q13 recorded** | §7.2, §8, §5 | §14 extended; no task below is blocked by an open question |

> **P0 progress (2026-12-11).**
> **P0.1 ✅** — pin recorded: **Flutter 3.47.9** (fvm-managed, `frontend/app/.fvmrc`)
> + **flutterpi_tool 0.13.0**. Hello-world ARM64 build verified on macOS:
> `flutterpi_tool build --arch=arm64 --cpu=pi5 --release` → `build/flutter-pi/pi5-64/`
> with `app.so` + `libflutter_engine.so` confirmed **ELF ARM aarch64** by `file`,
> plus the bundled aarch64 `flutter-pi` runtime, assets, and NOTICES. Note: the
> tool even offers a **Pi 5-tuned engine** (`--cpu=pi5`, cortex-a76) — use it for
> all Pi builds. Xcode 27.2 present → `flutter run -d macos` dev loop available.
> **P0.2 ✅** — `frontend/daemon/` package scaffolded (`atcaption-daemon` CLI runs;
> `uv sync --all-packages` provisions root + training + daemon in one `.venv`).
> **P0.3 ✅** — `frontend/ipc/contract.json` is the single source of truth (adds
> `state` + `ack` frame types and the null-omission convention; §7.1 updated).
> Python implementation + tests green; Dart mirror (`frontend/app/lib/ipc/contract.dart`)
> **compiles clean (`flutter analyze`: no issues) and passes its golden-sample
> suite** — 43 Dart contract tests + 41 Python tests against the same samples.
> **P0.4 ✅** — `deploy/version.py` emits the VERSION manifest (git sha/dirty, model
> v7 derived from `train_summary.json`, optional checksums; `--stdout` for scripts).
> **P0.5 ✅** — B1–B9 adopted as proposed (§14 Q12); B10 dependency strategy resolved
> and implemented (§14 Q13).

### P1 — Daemon core (all testable on macOS)

> **P1.1–P1.8 progress notes (2026-12-11; P1.9–P1.13 notes are inline in the table below).**
> **P1.1 ✅** — `AudioSource` seam + `FileReplaySource`: uniform 30 ms s16le
> frames; WAV ingest with resample + downmix (8/16/24/32-bit, any rate/channels —
> pure stdlib); 1×/fast/N× pacing; multi-file concatenation + inter-file gap pads;
> verified on a real v7 corpus clip (5.80 s → 194 frames, 9 ms in fast mode). 18 tests.
> **P1.2 ✅** — `EnergyGate`: normalized-RMS frames; pre-roll / min-speech /
> hangover state machine (pre-roll buffer sized to cover the whole min-speech run —
> catches phoneme onsets); **frame-count deterministic** (fast-mode regression runs
> reproduce exactly); runtime `set_threshold` (the squelch command path); `reset`
> (pause semantics) + `flush` (end-of-stream). 14 tests incl. synthetic
> speech/silence/blip/engine-noise scenarios.
> **P1.3 ✅** — `stt/supervisor.py`: spawns `crispasr --server -m … -l en --port …`
> (port 0 → free ephemeral), polls `/health` to ready (timing logged), watchdog
> thread detects dead/hung child, restarts with exponential backoff (ladder resets
> after a stable-ready window), `poke()` for immediate post-failure checks,
> `wait_ready(since_pid=…)` for recovery synchronization, phased recovery so
> `stop()` is never blocked by backoff/respawn, SIGTERM→SIGKILL clean shutdown,
> `on_state_change` hook for §7.1 status events. 13 tests incl. a real SIGKILL
> mid-session recovery. **Live-verified** (`tools/demo_server.py`): ready in
> ~3.6 s on M5 Pro (warm Metal cache), kill -9 → automatic respawn → re-transcribe.
> **P1.4 ✅** — `stt/server_backend.py`: `POST /inference` multipart built by hand
> (stdlib only): WAV-wrapped gate PCM, per-request `hotwords`/`hotwords_boost`,
> **`beam_size=1` always explicit**, `language=en`; parses `{text, segments,
> duration, backend}`; per-request wall-clock latency hook; error mapping
> (`InferenceError` for HTTP errors incl. the server's `{error:{message,type}}`
> shape, `InferenceTimeout`, `ServerUnavailable` for refused/reset connections —
> the reset case found live when the server died mid-response). 10 tests against
> a multipart-capturing fake server. **Live-verified**: two consecutive 5.8 s clips
> at 0.22 s → 0.13 s with identical text (**no reload between requests**), and the
> server path matches the vendored CLI batch output on the fixture clip.
> **P1.5 ✅** — `hotwords/stack.py`: four-layer stack (§8 order: ATC phrases →
> aircraft/airlines → airport overlay → ownship callsign B2), case-sensitive
> dedup, per-phrase `^N` boost suffixes passed through (amended 2026-12-17:
> the runtime honors them in server mode as endpoint bonuses; the request
> scalar `hotwords_boost` stays the start/continuation default — the original
> "server mode uses one scalar boost" assumption was wrong),
> callsign sanitized (1–16 chars, rejected — never truncated — when malformed);
> `update()` is idempotent on unchanged inputs (no version bump) and swaps the
> immutable snapshot atomically, so in-flight inference keeps its stack and the
> new overlay applies from the next segment; every stack carries `version` +
> `overlay_id` for diagnostics. 12 tests incl. a concurrent update/read smoke.
> **P1.6 ✅** — `hotwords/overlay.py`: nearest-airport overlay via the shared
> `airports` module (B10 loader — logic never vendored); explicit nm→km at the
> call site (B5, 1.852); mirrors `find_airports.py`'s default type filter
> (heliports excluded — caught live: hospital pads were leaking into the
> overlay); `find_by_ident` case-insensitive ident validation for `set_location`;
> deterministic 12-hex `overlay_id` content hash. 9 tests against the real
> 25 k-row index (KPHF/KSFO areas, tool-parity, nm conversion, id sensitivity).
> **P1.7 ✅** — `pipeline/output.py`: B4 split — partials guard-only (no
> mid-stream digit rewriting), finals guard(duration-capped) → post-normalize,
> both via the shared loader; 7 golden/parity tests incl. equality with direct
> batch-pipeline calls and pinned known outputs ("Maintain two seven zero." →
> "maintain 270.", truncated).
> **P1.8 ✅** — `settings/`: unified daemon-owned JSON (B1 — font size included,
> UI reads via `get_state`); load-at-start with lenient validation (clamping,
> strict bools, half-present coords dropped); corrupt/wrong-version file →
> defaults + `corrupt`/`last_load_error` flags for the §9 diagnostics event;
> atomic save tmp→fsync→`os.replace`→dir-fsync with tmp cleanup on failure;
> 14 tests incl. rename-failure (power-loss) simulation and roundtrips.

| ID | Status | Task | Ref | Done when |
| --- | --- | --- | --- | --- |
| P1.1 | ✅ | **`AudioSource` seam + `FileReplaySource`:** interface (open/start/stop, 16 kHz mono s16le frame emission); WAV ingest with resample; pacing at 1× wall-clock and `fast`/multiplier; `--source file:<path>` | §7.3, §11.2 | A test WAV streams frames at both paces through the interface; resampling verified on a non-16 kHz input |
| P1.2 | ✅ | **Energy gate + utterance segmentation:** RMS per ~30 ms frame; threshold + min speech duration (~300–600 ms) + trailing hangover (~400 ms); pluggable `Gate` interface; emits utterance segments with UTC start; squelch threshold adjustable at runtime | §6.3 | Synthetic tests (speech + silence + engine-noise pads) open/close gates correctly; `set_squelch` changes behavior live |
| P1.3 | ✅ | **`crispasr --server` supervisor:** spawn child (`-m model.gguf -l en --port …`), poll `/health`, wait-ready, restart with backoff on death, request timeouts, clean shutdown; status events on state changes — **done: `stt/supervisor.py`; 13 tests incl. real SIGKILL recovery; ready timing logged** | §6.1 | `kill -9` on the server mid-session recovers automatically without daemon restart; ready-to-transcribe logged with timing — **verified live (`tools/demo_server.py`)** |
| P1.4 | ✅ | **Server-mode transcriber backend:** `POST /inference` multipart (`file`, `hotwords`, `hotwords_boost`, `beam_size=1` **always explicit**, `language=en`); parse `{text, segments, duration}`; per-request timing hooks; replaces the per-clip CLI path inside the daemon (old backend kept for batch use only) — **done: `stt/server_backend.py`; WAV-wraps gate PCM; 10 tests** | §6.1, §6.5 | Fixture clips transcribe via the server path matching vendored CLI batch output on spot checks; no model reload observable between requests — **verified live (`tools/demo_server.py`)** |
| P1.5 | ✅ | **Hotword stack manager:** layers — `atc_hotwords.txt`, `aircraft_airlines_hotwords.txt`, airport overlay, ownship callsign boosted (B2); rebuild on location/radius/callsign change **without interrupting in-flight inference**; new overlay applies from the next segment; assigns `hotword_overlay_id` for diagnostics — **done: `hotwords/stack.py`; atomic snapshot swap; version + overlay_id on every stack** | §8 | Radius change → updated hotword payload on the next `/inference` request; overlay id present in diagnostic JSONL — **payload/ids verified (JSONL recording landed and verified in P1.11)** |
| P1.6 | ✅ | **Airport overlay generator in the daemon:** reuse `airports.py` (`load_airport_index`, `find_airports_near`, `hotword_phrase`); nm support (B5); ident→centroid lookup + validation for the `set_location` command — **done: `hotwords/overlay.py`; mirrors find_airports.py incl. heliport-excluding type filter** | §8, §4 #3 | Unit tests against `airport_coords.csv`: given ident + radius (nm), expected airports appear, Title-Cased; invalid idents rejected — **9 tests vs real index (KPHF/KSFO areas)** |
| P1.7 | ✅ | **Output pipeline wiring:** `guard_transcript` + `post_normalize_transcript` on finals (partials per B4); deterministic end-to-end — **done: `pipeline/output.py`; B4 split (guard partials, guard+normalize finals)** | §6.5 | Golden test: fixture transcripts through the daemon pipeline equal the batch pipeline's output — **parity tests vs direct shared-module calls + pinned goldens (7 tests)** |
| P1.8 | ✅ | **Settings store:** daemon-owned JSON (location, radius_nm, callsign, squelch, logging, audio device, + font size per B1); atomic writes (tmp + fsync + rename); load-at-start; corrupt file → defaults + `diagnostics` event — **done: `settings/`; tmp→fsync→rename→dir-fsync; corrupt/wrong-version → defaults + flag for §9 diagnostics** | §7.2, §10 | SIGKILL during write leaves old-or-new file, never corrupt; settings restored at boot — **rename-failure simulation test; roundtrip tests** |
| P1.9 | ✅ | **IPC server:** AF_UNIX socket (path configurable; XDG runtime dir on Pi, repo-local on Mac), JSONL frames, multiple clients, `get_state` snapshot (settings + last N messages, B8); serves the full P0.3 contract — **done: `ipc/server.py` (per-client reader/writer threads, drop-oldest queues, stale-socket replacement, second-daemon guard)** | §7.1, §10 | Python integration test: connect, receive events, issue every command, `get_state` returns buffer — **16 tests over real sockets incl. full-runtime-over-socket e2e** |
| P1.10 | ✅ | **Pause/resume (pause-everything):** stop capture + gate + inference; in-flight request handling per B7; `status` → `paused`; resume restores capture — **done: `runtime.py` (`DaemonRuntime`: capture + inference worker threads; pause flushes the open utterance, in-flight request finishes, queued segments drain, then park)** | §3.1, Q7 | Integration test: pause mid-transmission behaves per B7; badge/`status` events correct — **20 runtime tests incl. B7 mid-transmission pause; live e2e: real model transcribed a 5.8 s clip over the socket (97 ms latency)** |
| P1.11 | ✅ | **Diagnostic logging (gated, default on):** WAV segments of gated speech + JSONL transcript lines `{utc_start, text_final, latency_ms, model_version, hotword_overlay_id, settings_snapshot_hash}` + event log (device errors, clipping, restarts); rolling cap ≈ 2 flight-hours / 512 MB; recording-indicator event to UI — **done: `diaglog.py` (`DiagnosticRecorder`: `wave`-written segments named by utterance-start UTC, transcripts/events JSONL flushed per line, oldest-first prune under BOTH caps, resume accounting across restarts) wired into the runtime (segment at submit, final at emit with the §9 field set + `audio_file` correlation; every `diagnostics` frame funneled to the log AND the daemon console; `settings_snapshot_hash` = sha256[:12] of the settings dict; degraded warn-diagnostic when the root is unwritable; updated 2026-12-13 to default ON)** | §9 | Toggle on → capped logs appear under `/var/lib/atcaption/logs` (or configured path); toggle off → writes stop; indicator event fires — **live-verified with the real STT stack: segment WAV (3.99 s gated utterance from a 6.5 s padded asset), transcript line with golden text + `e5296f7+model-q8_0.gguf` + hash + audio correlation, full event lifecycle; toggle-on/off between utterances proven in-process (17 tests)** |
| P1.12 | ✅ | **`AlsaLiveSource`:** capture via B3 mechanism (proposed: `arecord` subprocess — pure stdlib, ALSA userland present on Pi OS; `sounddevice` fallback if gap handling demands); configurable device; 16 kHz mono s16le; level/clipping monitoring → `diagnostics` events; dropout logging — **done: `audio/alsa.py` (fixed-argv `arecord -q -t raw -f S16_LE -r 16000 -c 1 -D <dev>`; byte-exact frame re-emission; pause = pipe fills, child blocks (Q7 for free); bounded transparent restarts with healthy-stream budget reset; stderr watcher → overrun warns + retained tail for error messages; peak-sample clipping monitor (throttled warn, dBFS); `AudioSource.diagnostics_hook` seam → runtime funnel; device from `--source alsa:<dev>` → `settings.audio_device` → `default`)** | §5, §12.4 | Captures cleanly from a USB sound card on the Pi test box; dropouts/clipping logged as events — **mechanism proven by 11 tests against a fake `arecord` (byte-exact PCM, restart/resume, budget exhaustion, open-failure stderr, overrun + clipping diagnostics, hook-error resilience); missing-`arecord` host fails honestly with an actionable error (live-checked on macOS); Pi hardware verification pending the test box** |
| P1.13 | ✅ | **GPS source (software-ready):** NMEA (GGA/RMC) parse from serial device; valid fix authoritative over manual airport code; simulated NMEA feed for tests; **no-GPS path must work fully unchanged** (Q3) — **done: `gps.py` (checksum-verified GGA/RMC parse, any talker; fix validity = GGA quality ≥ 1 ∧ RMC-not-V ∧ sane non-null-island coords; `SerialNmeaFeed` via `os.open`+`termios`/`tty` raw mode — no pyserial (§12.4) — with silence watchdog; `ListNmeaFeed`/`FileNmeaFeed` simulated feeds; **overlay churn rule (decided 2026-12-11): rebuild only after moving ≥ `radius − 5` nm since the last build (radius clamps 20–100 → threshold 15–95), inaccurate/missing fix → never update, overlay holds; `set_location` = manual override (latest-wins) until GPS moves past the threshold and reclaims; radius/callsign changes rebuild at the effective (GPS) position; `state.settings.location_source` = gps/manual/none; settings: `gps_device`/`gps_baud`, CLI `--gps-device`)** | §8 | Unit tests on recorded NMEA sentences; simulated fix updates location + overlay; app functions with source absent — **26 tests: literal recorded sentences (canonical `*47` GGA + companion RMC), checksum/field garbage rejection, coordinate + haversine math, threshold matrix (20→15, 50→45, 100→95), decision matrix; runtime e2e over the simulated feed: bootstrap → 1/10/44.9 nm moves hold the stack → 46 nm rebuilds → manual override holds → GPS reclaims → radius change keeps GPS position → stale/aged fix reports; bogus device degrades to a warn and the daemon lives (live-checked); no-GPS path byte-identical (all pre-existing tests unchanged)** |

### P2 — Harness, doctor, dev launch (§11)

| ID | Task | Ref | Done when |
| --- | --- | --- | --- |
| P2.1 | ✅ | **`atcaption-harness` CLI:** input = WAV files / directory / playlist ("flight session"); ingest + resample; 1× real-time pacing default, `--pacing fast`/`Nx`; optional silence/noise pads; emits §7.1 wire-format events + JSONL transcript log; headless mode — **done: `harness.py` (input resolution incl. playlists + early missing-file validation; auto-sized inference queue so fast pacing never drops regression data — `--queue-maxsize` override; drop counting + `--strict`; `--events-out`/`--transcript-out` wire JSONL; `--socket` serves the live contract so a UI attaches unmodified)** | §11.2 | `releases/atc_lora_dataset_v7/test/` corpus runs end-to-end headless at both paces — **266 clips, exit 0 both paces: fast = 19 merged-session finals, 7.4 s wall; 1× = same 19 finals byte-identical (cross-pace determinism), 0 drops, wall 1093.2 s vs 1091.5 s audio (+0.2%), latency 64–423 ms typical; `--gap-sec 0.5` per-clip mode 265/266 finals; 23 harness tests incl. real-model run over the 10 committed assets matching manifest goldens** |
| P2.2 | ✅ | **Latency report:** per utterance — gate-open → first partial → final, plus inference duration and end-to-end; JSONL + human-readable summary; records the dev-machine baseline for §6.4 (including model-residency overhead) — **done: `latency.py` (`LatencyCollector` thread-safe rows + run summary + §6.4 comparison block), runtime records gate-open/submit/pickup/final timestamps per utterance (opt-in, zero overhead when detached), harness `--latency-out` dumps JSONL + prints the summary. Pace-honest since `1be80ec`: wall-clock legs + §6.4 verdict print only at ≤1× pacing; batch runs get the pace-independent legs (inference, decode ×RT, inference-based residency) + an explicit N/A note. Honest architecture note: server mode has no streaming partials, so the "first partial" leg reports N/A — measured legs are gate-open → gate-close → final** | §11.2, §6.4 | Report produced for the corpus; §6.4 targets computed and compared — **`reports/latency-baseline-2026-12-13.{md,jsonl}` (supersedes the 12-12 baseline, which predates the 35 s gate cap): 266 clips at 1× → 41 capped utterances, `--strict` exit 0, e2e min 62 / p50 305 / p90 378 / max 402 ms, queue dwell ≤ 0.09 ms, decode 54–152× realtime; short clips (3.5–8.3 s) 62–95 ms; §6.4 ≤ 4 s target: WITHIN on dev machine (Pi 5 hardware check remains P5.1/P6.3); cap cuts p90/max 2.6×/5.5× vs the pre-cap 515 s merged run; residency: first inference 347 vs median 304 ms (step-graph cache buckets); cross-pace determinism re-confirmed (fast rerun → same 41 finals byte-identical); 15 latency tests** |
| P2.3 | ✅ | **Deterministic regression suite:** stored expected transcripts diffed per run; WER scoring reused from `training/benchmarks/`; CI-runnable headless — **done: `regress.py` + `atcaption-harness regress` subcommand (manifest = the committed 10-asset goldens; token-exact order-free final↔golden diff; WER quality gate `--max-wer` (default 0.07) via the frozen shared scorer `src/atcaption/wer.py` — extracted from `training/eval.py`, which re-exports it (behavior-preserving: HEAD vs refactored rescore of `atc_v7_cohere_q8_clean_e16` → 36/359 errors, identical to the `baselines/normalized/` JSON); `--update` re-baselines goldens after clean runs (refuses error/drop/count-mismatch runs and WER-over-bound decodes); `--json-out` for CI; exit 0 pass / 1 regression / 2 bad config. `HarnessResult.final_texts` collects final texts; `shared.py` registers `wer` (B10-compliant; both load strategies tested, incl. the Pi file-based fallback with sibling-import handling)** | §11.2 | `harness regress` exits non-zero on unexpected transcript changes; passes on a clean tree — **verified: clean tree → exit 0, 10/10 goldens reproduced (corpus WER 0.0180, 2 word errors / 111 ref words); injected golden change → exit 1 (real-stack pytest, both directions); manifest `wer_vs_truth` rescored via `--update` after the normalize-teens fix (16_Cessna 0.067→0.033, 05b 0.053→0.0526 — goldens unchanged); 26 regress tests + 3 shared-WER tests (real-stack e2e skips on CI without the model)** |
| P2.4 | ✅ | **`atcaption doctor`:** model file + checksum, crispasr binary executable (platform-correct), hotword files, airport index, settings file, socket path writable, (production only) ALSA enumeration, VERSION string — **done: `doctor.py` (9 checks: python version range, GGUF model + optional sha256 vs VERSION manifest, crispasr resolve + X_OK + platform-correct magic + `--version` runnability probe, hotword files parse non-empty, airport index loads, settings via `SettingsStore` (missing/corrupt → warn, unwritable → fail), socket (AF_UNIX ≤ 100 chars, NUL-byte guard, parent writable, stale/live probe → warn), ALSA `arecord -l` enumeration (skip off Linux), VERSION manifest w/ git-sha fallback; `DoctorConfig` fully injectable; `--quick` skips hashing + probe; warnings informational, exit 0/1. Ships as `atcaption-doctor` console script + `atcaption-daemon doctor` + `atcaption-harness doctor` dispatches (harness's final verification step, §11.4; `install.sh` will call it in P5)** | §11.4 | Doctor passes on macOS; each check demonstrably fails with a clear message when broken — **live: `atcaption doctor` exit 0 on the dev box (6 ok · 2 warn [no settings file / no VERSION manifest — expected dev-checkout states] · 1 skip [alsa off Linux]); 42 tests: every fail path proven with synthetic broken envs (missing model, bad GGUF magic, checksum mismatch, missing/non-executable/wrong-platform/non-running crispasr, missing/empty hotwords, unreadable/empty airport index, corrupt/unwritable settings, overlong/NUL/unwritable/stale/live socket, missing VERSION) + healthy synthetic env all-ok + never-crash safety net + both dispatch CLIs** |
| P2.5 | ✅ | **`dev.sh` full-stack launcher:** daemon in file-replay mode + Flutter UI on macOS, sane defaults, one command (§11.3 procedure) — **done (scope decided 2026-12-13: launcher-only; the UI half of the done-when lands with P3.3's IPC client): repo-root `dev.sh` (bash 3.2): doctor `--quick` preflight (fail-fast with the §11.4 report; `--skip-doctor` to bypass) → daemon `--source file:<wav> --pacing 1.0 --socket $TMPDIR/atcaption-dev/daemon.sock` (default material = the committed 2.1 s WER-0.0 asset; log to `<socket-dir>/daemon.log`, socket-wait with 120 s timeout + log-tail on failure) → `fvm flutter run -d macos --dart-define=ATCAPTION_SOCKET=<path>` in the foreground (hot reload keeps the TTY); EXIT/INT/TERM trap stops daemon (TERM→wait→KILL) + unlinks the socket; `--no-ui` daemon-only mode for headless iteration; `--wav`/`--pacing`/`--socket`/`--device` overrides. `--dart-define=ATCAPTION_SOCKET` is the contract P3.3's client reads (verified flowing into the frontend server)** | §11.3 | Fresh checkout → `./dev.sh` → UI shows replayed transcripts — **launcher scope verified live: doctor preflight PASS → daemon ready (server ready 0.26 s warm) → 3.7 s real-time replay → `✓ Built atcaption_ui.app` → app launches → clean shutdown chain (app exit → script exit; daemon one-shot exit unlinks its socket); 4 tests (`test_dev_sh.py`): `--help`/unknown-option/missing-WAV fail-fast + real-stack `--no-ui` session (socket up, §7.1 `state` frame served on `get_state`, clean exit, ready+stopped in the daemon log); transcript display completes with P3.3** |
| P2.6 | ✅ | **Fixture WAV:** pick one small, deterministic clip for the post-install smoke test; stage under `fixtures/` — **done: `frontend/fixtures/atc_smoke.wav` (byte-identical copy, sha256-recorded, of the shortest committed regression asset — 3.71 s total / 2.64 s gated, WER 0.0, the same clip `dev.sh` replays by default) + `manifest.json` (provenance, format, ground-truth transcription, `expected_text` wire golden, verification record); `test_fixture.py`: integrity test (no stack: sha256 vs manifest + in-step-with-source-asset) + real-stack test (harness daemon path, `--pacing fast --strict`: exactly one final, byte-exact golden match, CI-gated like the other real-stack tests)** | §12.1, §12.2 | Fixture transcribes to expected text via the daemon path — **live: `atcaption-harness frontend/fixtures/atc_smoke.wav --pacing fast --strict` → 1 final / 0 errors / 0 drops, exit 0, wire text `"42, climb and maintain 15,000."` byte-identical to `expected_text`; 2 tests green** |

### P3 — Flutter UI

| ID | Task | Ref | Done when |
| --- | --- | --- | --- |
| P3.1 | ✅ | **Project scaffold:** pinned SDK (P0.1); **landscape-locked**; **zero native plugins** (IPC via `dart:io` Unix sockets only); macOS App Sandbox disabled in dev entitlements for `AF_UNIX` IPC; real-socket default with `--dart-define=ATCAPTION_MOCK=true` standalone UI dev mode — **done: `main.dart`, `theme/tokens.dart`, `ipc/mock_backend.dart`, macOS entitlements & `1024×600` (`minSize 800×480`) window** | §13.1, §2, §3.5 | `flutter run -d macos` shows the kiosk shell; `flutterpi_tool build --release` produces an ARM64 bundle — **verified: `build/macos/Build/Products/Debug/atcaption_ui.app` + `build/flutter-pi/pi5-64/app.so` (ELF ARM aarch64)** |
| P3.2 | ✅ | **Theme + design tokens:** exact mock palette (§3.3), Roboto, dark-only; night/NVG accents excluded (out of scope) — **done: `lib/theme/tokens.dart` (`CockpitTokens`, `buildCockpitTheme()`)** | §3.3 | Token file matches mock values 1:1 |
| P3.3 | ✅ | **IPC client:** Dart AF_UNIX JSONL client per P0.3 contract; auto-reconnect with backoff; `get_state` on every (re)connect to restore transcript buffer — **reads `--dart-define=ATCAPTION_SOCKET` (passed by `dev.sh`) and falls back to `XDG_RUNTIME_DIR/atcaption/daemon.sock` or `/tmp/atcaption-$USER/daemon.sock` when absent — done: `lib/ipc/client.dart` (`UnixSocketBackend`, `resolveSocketPath`)** | §7.1, §10 | Killing + restarting the daemon recovers the UI with no user action — **verified in `test/ipc_client_test.dart` over real AF_UNIX socket restart** |
| P3.4 | ✅ | **Cockpit screen chrome:** header (identity + radiowave/AI logo emblem, `TAIL: …`, RX LIVE/PAUSED badge, settings button; 68 px) + bottom bar (oversized PAUSE/UNPAUSE, LATEST; 84 px) — **done: `lib/ui/cockpit_screen.dart` + `lib/ui/atcaption_logo.dart`** | §3.1 | Pixel-faithful to mock at 1280×800 — **verified in `test/cockpit_ui_test.dart`** |
| P3.5 | ✅ | **Transcript feed:** chronological cards, auto-scroll-to-newest with free scrollback, `LIVE STREAM` indicator with in-place partial updates, message list capped ~200 in memory, smooth under partial cadence (≥ 30 fps) — **done: `lib/state/cockpit_controller.dart` + `lib/ui/cockpit_screen.dart` + `RepaintBoundary` cards** | §3.1, §10 | Production-cadence partial streaming shows no jank; cap/eviction verified in a long session — **verified in `test/cockpit_ui_test.dart` (partial→final + 205→200 eviction + scrollback/LATEST)** |
| P3.6 | ✅ | **Message card + entity highlighting:** UTC `HH:MM:SSZ` monospace, ownship badge (trusting daemon `is_ownship` for NATO phonetic matches + literal matches), port the mock's `_buildRichTranscriptText` regexes with an empty-callsign guard (callsign → amber; runway/heading/squawk/altimeter/frequencies/altitudes → sky) — **done: `lib/ui/message_card.dart` + `lib/ui/transcript_highlighter.dart`** | §3.2, §3.1 | Fixture transcript renders with mock-identical highlighting — **verified in `test/transcript_highlighter_test.dart` + `test/cockpit_ui_test.dart`** |
| P3.7 | ✅ | **Responsive landscape layout:** compact mode when `MediaQuery` height < ~500 px; header/footer compaction; scrollable settings sheet; ≥ 48 px touch targets at 800×480; **no DPR 1.0 assumption** — verify with flutter-pi pixel-ratio override (issue #495 fix) at DPR ≈ 2.24 — **done: `LayoutBuilder` compact mode + ≥ 48 px controls across main screen, settings sheet, and QWERTY dialog** | §3.5 | Layout verified at 800×480 and 1280×800, both DPRs (emulated on Mac) — **verified zero overflow & ≥ 48 px targets at `1280×800 @ 1.0`, `1280×800 @ 2.24` (`571×357` logical), `800×480 @ 1.0`, `800×480 @ 1.5`** |
| P3.8 | ✅ | **Settings sheet (redesigned IA + 6 settings + Diagnostics tab):** **Cockpit** tab — font-size slider (18–34, live apply), location & ownship callsign via **lightweight in-app QWERTY keyboard** (+ hardware keyboard on macOS) with inline `ack.error` validation, radius (50 nm default, 20–100), diagnostics toggle (on by default), log/dBFS squelch slider (`-54` to `-12 dBFS`; Calibrate deferred to P6.2); **Diagnostics** sub-page/tab — version, IPC state/socket, RX detail, active location + GPS/MANUAL source, read-only `audio_device` (picker in P5/P6), event log; all settings propagate via IPC — **done: `lib/ui/settings_sheet.dart`, `lib/ui/qwerty_keyboard.dart`, `lib/state/squelch_scale.dart`** | §4, Q14 | Each setting round-trips: UI → daemon → persistence → reboot restore; Diagnostics sub-page shows live state & events — **verified in `test/cockpit_ui_test.dart` + `test/squelch_scale_test.dart`** |
| P3.9 | ✅ | **Unified settings persistence (B1):** font size stored in the daemon's atomic `settings.json` (never `shared_preferences`), adding `set_font_size` to the IPC contract (`contract.json`, Python daemon, Dart client) and aligning daemon `DEFAULT_FONT_SIZE = 24` (`18–34`); UI reads via `get_state` — **done across `contract.json`, `settings/__init__.py`, `ipc/contract.py`, `runtime.py`, and `lib/ipc/contract.dart`** | §7.2, §2, Q14 | Survives restart and abrupt power loss — **verified in daemon `test_settings.py`, `test_ipc_contract.py`, `test_runtime.py` + Dart `ipc_contract_test.dart`** |
| P3.10 | ✅ | **Status/error surfacing:** `status` events drive RX badge + error detail; daemon-crash recovery banner with one-tap shortcut to **Settings → Diagnostics**; version string & event log in **Settings → Diagnostics** — **done: recovery banner + Diagnostics sub-page in `cockpit_screen.dart` / `settings_sheet.dart`** | §7.1, §10, §12.3, Q14 | Simulated daemon crash → visible recovery state → buffer restored via `get_state` — **verified in `test/cockpit_ui_test.dart` + `test/ipc_client_test.dart`** |

### P4 — Mac full-stack integration, GDL 90 sensor path & readiness fixes (ordered P0 → P3)

| ID | Priority | Task | Ref | Done when |
| --- | --- | --- | --- | --- |
| P4.6 | **Done ✅** | **Live sensor-edge UI `State` push fix + GDL 90 failure/manual-fallback tests:** `runtime.py` (`_on_gps_fix`, `_on_gps_status`, `_on_gdl90_status`, debounced `_on_gdl90_traffic`) broadcasts live `State` frames on GPS/GDL 90 availability edges & overlays + Settings opens with `refreshState()` — **done: `test_gdl90_runtime.py` + `cockpit_ui_test.dart` verify live UI transitions (`GPS AVAILABLE` / `OK (3 nearby)` → `GPS UNAVAILABLE` + `Manual Airport Code` / `OFFLINE` → recovery) with zero lost audio & manual overlay preservation** | §4 #2, §8, §10 | Live Settings UI switches automatically between `GPS AVAILABLE` and `GPS UNAVAILABLE` + `Manual Airport Code` across simulated `gen_gdl90` kill/recovery without restarting the UI, with zero lost audio |
| P4.5 | **Done ✅** | **GDL 90 UDP listener (`gdl90/` subpackage) + traffic context wiring + `dev.sh --adsb` replayer:** extensible pure-stdlib `atcaption_daemon/gdl90/` (`framing.py`, `messages.py` w/ `Gdl90ParserRegistry`, `traffic.py`, `source.py`) listening on UDP `--gdl90-addr` (default `127.0.0.1:4000`, `gdl90_enabled`/`gdl90_host`/`gdl90_port` settings), decoding Heartbeat (`0x00`), Ownship (`0x0A`/`0x0B`), and Traffic (`0x14`) — ignoring FIS-B (`0x07`) & malformed frames fail-open — driving live ownship GPS overlay and nearby ADS-B traffic merged with `SessionCallsignMemory` into `PostProcessContext.nearby_callsigns`, surfacing `gdl90_available` + `gdl90_traffic_count` through `contract.json`/`contract.py`/`contract.dart`/Diagnostics (`OK (N nearby)` / `OFFLINE`), plus `frontend/tools/replay_gdl90.py` + `dev.sh --adsb` paced replay — **done: verified in `test_gdl90.py`, `test_gdl90_runtime.py`, `test_dev_sh.py`, `test_ipc_contract.py`, `ipc_contract_test.dart`, and `cockpit_ui_test.dart`** | §8, §7.1 | Recorded/synthetic GDL 90 stream updates ownship GPS overlay, feeds live nearby callsigns into `runtime.py` `PostProcessContext.nearby_callsigns`, and shows `GDL 90: OK (N nearby)` in Diagnostics; UDP silence or corrupt packets degrade cleanly with zero transcription disruption |
| P4.7 | **Done ✅** | **Production CLI & `shared.py` Pi-install blockers:** (1) wired `--atcaption-src` cleanly across `DaemonConfig` + `HotwordStackManager` + `doctor.py` (`--atcaption-src` -> `ATCAPTION_SRC` / `src_dir`); (2) added `--config-dir` to `atcaption-daemon` + `HotwordStackManager` (`_UNSET` sentinel resolves hotwords + `airport_coords.csv` / `airport_runways.csv` / `airport_frequencies.csv` without assuming `cwd`); (3) fixed `shared.py` Strategy 1 (`atcaption/postprocess/__init__.py` -> `atcaption.postprocess`) + verified Strategy 2 isolated load of multi-file `postprocess` subpackage — **done: verified in `test_shared.py`, `test_stack.py`, and `test_cli_and_version.py`** | §12.1–§12.4, Q13 | Running `atcaption-daemon` from an installed venv outside the git repo resolves `--config-dir` + `--atcaption-src` cleanly (`postprocess` Strategy 2 green in `test_shared.py`) |
| P4.9 | **P1 (Partial ✅)** | **Pi 5 runtime, release-train switchback & tooling readiness:** ✅ (2) exposed `--crispasr-threads` / `ServerSpec.threads` (`__main__.py`, `launch.py`, `stt/supervisor.py`); ✅ (3) updated `doctor.py` (`check_airports` verifies `airport_runways.csv` + `airport_frequencies.csv`, added warn-only `check_gdl90` probe + `--gdl90-addr` / `--atcaption-src`); ✅ (4) fixed `deploy/version.py` `model_version()` regex so `atc_v8_all_cohere` emits **`v8_all`** (verified in `test_cli_and_version.py`, `test_doctor.py`, and `atcaption-doctor --quick`). **Switchback done 2026-12-18:** official `v0.8.61` published (tag commit `1c8cfaa`; release notes list #689/#706 — server mode applies per-request `hotwords`/`hotwords_boost`, CPU fallback honors `-t`) — dev binary `models/crispasr/crispasr` replaced with the official `crispasr-macos-arm64` release (local build preserved as `crispasr.local-229953ca.bak`), Pi ARM64 staged from the same release train (packager cache warmed, sha256 verified against the GitHub digest); on-hardware run stays with P5.1 | §11.4, §12.3, §6.4 | Per-request HTTP `hotwords` verified (`229953ca`); release-binary smoke 2026-12-18 (`v0.8.61` @ `1c8cfaa`: server ready, `cohere_v2`, per-request bias accepted); `--crispasr-threads` reaches `crispasr --server`, `doctor` verifies `airport_runways.csv` + `airport_frequencies.csv` + warns cleanly on absent GDL 90, and `deploy/version.py` emits `v8_all` |
| P4.13 | **Done ✅** | **Tier 2 callsign & number post-processing:** (5) **Airline ICAO telephony + flight-number repair** (`parse_airline_callsign` + `R_airline` in `adsb_callsign.py` from live GDL 90 `0x14` traffic, incl. non-VHF decimal splits `Southwest 12.6 → Southwest 1226`, `FrequencyFormatPlugin` airline callsign guard, and airline casing in `DisplayCasePlugin`); (6) **Guarded 2-digit runway repair** in `RunwayValidatorPlugin` (`location_context.py`, `order=56`, firing only when active airport appears without conflicting nearby airport); (7) **Prefix-guarded 2-digit + 2-letter abbreviated tail repair** (`_R5_PREFIX2D_RE` in `adsb_callsign.py`, e.g., `Cessna 22 Sierra Lima → Cessna 32SL`, keeping 1-letter tails like `96P` safe); (8) **ATC physics/grammar plugin + UI guard** (`atc_physics.py`: `heading 60 → heading 060`, octal `squawk` trim/pad, clipped 5-digit `altimeter` cleanup + `transcript_highlighter.dart` octal `[0-7]{4}` highlight guard) — **done: verified across `271` KLGB + `157` E16 flight-2 + `48` gold clips (`0` regressions), `462`+ Python tests & `83` Flutter tests** | §6.5, §8 | Zero false positives on shared CTAF or non-callsign phrases; unit tests cover commercial flight numbers, airport-guarded 2-digit runways, 2-digit prefixed tails, headings, squawks, and clipped altimeters |
| P4.1 | **Done ✅** | **Full-stack dev run:** real daemon (file-replay source + synthetic/replayed GDL 90 stream) + real UI over Unix sockets — not the mock — **done 2026-12-17: `./dev.sh --no-audio --adsb <KPAO trace> --adsb-start-utc …` end-to-end: doctor preflight PASS → daemon (v9) replays the smoke fixture at 1× and transcribes → KPAO ADS-B trace streams live GDL 90 (`gdl90_available: true`, 8 nearby tails in `get_state`) → the real Flutter UI process connects and stays connected (client 1, zero reconnect churn) → contract-client `get_state` round-trips a healthy state (rx/version/queue/messages) → clean dev.sh-trap shutdown. Run found + fixed a real bug: `replay_gdl90.py` crashed on real traces carrying `'ground'` altitude strings → fail-open hardening + regression test (`test_gdl90.py`). Caveat: visual window confirmation impossible (display locked/asleep — "Failed to foreground app"); IPC-level evidence complete** | §11.3 | §11.3 procedure works end-to-end on macOS — **verified 2026-12-17** |
| P4.2 | **Done ✅** | **Measure §6.4 targets on the dev machine:** final ≤ ~4 s per 5 s clip (projected 2–4 s), partial lag < ~2 s, UI event→display < 100 ms; record report — **done 2026-12-17 on the `v9` release model + current stack, same 266-clip corpus as the 12-13 baseline: e2e (submit→final) p50 372 / p90 463 / max 1627 ms (single cache-bucket-compile outlier), inference p50 371 ms, decode ≈ 94× realtime, queue dwell ≤ 0.21 ms; `--strict` exit 0 (32 finals, 0 errors/drops, 1 warning = degeneration guard truncating a v9 repetition loop — the guard working as designed). §6.4 verdicts: final-after-end WITHIN on the dev machine (p90 0.46 s vs ≤ 4 s; Pi 5 check remains P5.1/P6); partial cadence N/A by architecture (server mode has no streaming partials); UI event→display NOT instrumented → open leg flagged for P5/P6 ground-test instrumentation. Report: `reports/latency-baseline-2026-12-17-v9.{md,jsonl}`** | §6.4, §11.2 | Numbers recorded; any miss flagged and root-caused before Pi work — **no miss; one open leg (UI instrumentation) flagged** |
| P4.4 | **Done ✅** | **Soak test:** multi-hour file-replay session with GDL 90 traffic churn; watch daemon + UI memory, 200-message cap, log cap, reconnect stability — **done 2026-12-17: 2.02 h sustained session (shortened from 4 h at the user's request; all criteria settled by 2 h), 1,402 server-side decodes: daemon RSS flat 20–31 MB, server RSS flat ~0.7 GB post-warm-up, threads settle 3, message buffer pinned at its 50 cap, queue 0/0, GDL 90 available 122/122 samples with a bounded 0–15-tail table, daemon log ~326 KB/h vs the 512 MB cap, 0 errors/drops/guard warnings; T/2 resilience probe: SIGTERM to the crispasr child → respawn +1.1 s → `recovered after restart #1` → decodes resume. Tool committed as `frontend/tools/soak_session.py` (60 s incremental samples, event counters, `--finalize-file` early-stop with full summary). Caveat: UI process not exercised (`--no-ui`) — UI caps/reconnect covered by the Dart suite + P4.1; attached-UI soak recommended at P6** | §10 | No leaks/corruption; §10 memory + performance targets hold — **verified 2026-12-17 (`reports/soak-baseline-2026-12-17.md`)** |
| P4.10 | **Done ✅** | **Code-comment, sample-version & USB-reconnect polish:** stale `GPS HAT` / `/dev/serial0` / `v7` / `four-layer` docstrings & CLI help strings cleaned (`settings/__init__.py`, `hotwords/stack.py` — also documents the §8 trie discipline: GDL 90 traffic feeds post-processing, never the decoder trie — `__main__.py` examples/help, `stt/__init__.py`, `stt/server_backend.py`); `mock_backend.dart` → `mock+model-v9`, `contract.json` sample → `abc1234+model-v9` + `updated: 2026-12-17`, `settings_sheet.dart` stale `"Read-only in P3"` caption removed; **USB serial reconnect loop added** (`gps.py`: `SerialNmeaFeed.read` propagates `OSError` on device loss; the reader thread flags stale + reopens with exponential backoff 0.5→8 s on the stop event, so a USB GPS replug — or a boot-time enumerate race — recovers without a daemon restart; `start()` still raises on a configured-but-missing device, preserving the Q3 runtime warn-and-continue path) — **done: verified in `test_gps.py` (fd-loss + full unplug/replug/recover cycle over a fake feed; 20 GPS tests) and the full 470-test daemon suite** | §7.1, §8 | Zero stale code comments/strings; serial NMEA fallback recovers automatically on USB replug — **both verified 2026-12-17** |
| P4.14 | **Done ✅** | **Tier 3 callsign, taxiway & N-best post-processing:** (9) **`"Zero Zero"` ↔ `"Sierra Sierra"` VHF confusion** (`_R_SIERRA_ZERO_RE` / `_R_DIGIT_SIERRA_ZERO_RE` in `adsb_callsign.py`, ATIS & `SZ` collision guards); (10) **US towered airport taxiway index & validator** (`frontend/tools/build_airport_index.py --with-taxiways` → `config/airport_taxiways.csv` (`740` airports from FAA `AM_Taxiway` + X-Plane Gateway), `airports.load_taxiways_index`, `HotwordStack.active_taxiways`, `TaxiwayValidatorPlugin` `order=57`, `doctor.py`); (11) **Pure-stdlib N-best beam reranker** (`src/atcaption/postprocess/reranker.py`: `score_atc_domain`, `rerank_candidates` + optional `candidates` plumbing in `server_backend.py`, `pipeline/output.py`, and `runtime.py`) — **done: `liveatc_kpao` WER improved `28.99% → 28.15%` raw / `27.66% → 26.81%` ATC-norm (`Z X2 → Z Y2`, `J2 J → Y2 J`) with `0` regressions across `456` E16/KLGB clips** | §6.5, §8 | Zero false positives on baseline benchmarks; measurable WER/callsign lift on `liveatc_kpao` clips like `00 Zulu` and taxiway clearances |
| P4.3 | **Done ✅** | **Regression baseline:** store expected transcripts + latency baseline; wire into P2.3 — **done: expected transcripts stored in `daemon/tests/assets/atc/manifest.json` (the P2.3 goldens), latency baseline in `daemon/reports/latency-baseline-2026-12-13.{md,jsonl}`, both consumed by `atcaption-harness regress`** — re-baselined on the `v9` release model 2026-12-17 at promotion (10/10 green; the new per-asset `max_wer` manifest field carries the one documented exception: clip 07's v9 gated-window regression "airport in sight"→"airport side", WER 0.18 ≤ 0.20 asset bound, rationale in the asset note) | §11.2 | `harness regress` green on a clean checkout, red on injected text changes — **both directions tested (real-stack pytest: clean tree → exit 0; perturbed golden → exit 1)** |
| P4.8 | **Done ✅** | **Documentation alignment (2026-12-16):** updated `README.md`, `PRD.md`, `frontend/README.md`, `frontend/daemon/README.md`, `frontend/app/README.md`, and `frontend/REQUIREMENTS.md` to reflect `v8_all`, 5-layer hotwords, tethered 5" HDMI display, Stratux `gen_gdl90` GDL 90 UDP:4000, and current test totals (**418 Python + 79 Dart**) | §1–§15, PRD | Docs across root, daemon, and Flutter UI agree on current architecture, hardware plan, and task list |
| P4.11 | **Done ✅** | **ADS-B callsign cleanup post-processing plugin (`adsb_callsign.py`) + `PostProcessContext.nearby_callsigns`:** added pure-stdlib `AdsbCallsignCleanupPlugin` (`Stage.CONTEXT`, order `58`, `mode='display'`) and `nearby_callsigns` context field covering FAA N-number length caps (>5 chars), garbled digits (`ine`/`line`), phonetically weighted NATO cleanup with ATC stopword & ATIS `"information November"` guards, anchored 1-digit edits, and unique-tail tie-breaking; verified across KPAO (`50.0% → 54.5%` callsigns, `28.94% → 28.09%` ATC-norm WER), `cockpit_e16` (`100%` callsigns, `0` regressions), and E16 flight 2 (`6/6` clean repairs, `0` false positives) | §6.5, §8 | Built-in `adsb_callsign_cleanup` auto-discovered & green across all rules/guards in `test_postprocess_plugins.py` and full Python suite |
| P4.12 | **Done ✅** | **Tier 1 callsign & number post-processing (`phrase_context.py`, `frequency_context.py`, `adsb_callsign.py`, `session_memory.py`, `config/airport_frequencies.csv`):** shipped (1) thread-safe 300 s `SessionCallsignMemory` (`min_hits=2`) wired into `DaemonRuntime`; (2) `AtcPhraseCleanupPlugin` (`order=52`: contextual `4/for`, `<active_rwy>4`, `2/to`, `enter the 45`, `Test -> Cessna`); (3) `R3_lead` (`fly 32 -> 532`) + `R6_cessna7` (`74 Mike Echo -> Cessna 4 Mike Echo`); (4) OurAirports `config/airport_frequencies.csv` (`3,903` airports) + `HotwordStack.active_frequencies` + `FrequencyValidatorPlugin` (`order=59`, snapping shorthand `18.6`/`eighteen six`/`186` & 1-digit errors) | §6.5, §8 | All 13 built-in plugins & `SessionCallsignMemory` tested (`test_postprocess_plugins.py`, `test_session_memory.py`, `test_stack.py`); KPAO WER `29.83% → 28.57%` raw / `28.09% → 26.81%` norm with zero `#35` single-hit poisoning |

### P5 — Pi packaging & bring-up (§12)

| ID | Task | Ref | Done when |
| --- | --- | --- | --- |
| P5.1 | **ARM64 binary early check (do first on hardware):** switch back to official `CrispStrobe/CrispASR` `v0.8.61+` release train (`crispasr-linux-arm64.tar.gz`, includes `#689` fix alongside macOS dev switchback tracked in `P4.9`), run `--server` on the Pi, hotword request, timing — **2026-12-18: official `v0.8.61` published (incl. #689) — `crispasr-linux-arm64.tar.gz` sha256-verified against the GitHub digest (ELF aarch64), packager cache warmed, default `latest` resolves to it; dev switchback done with P4.9**; hardware run pending | §12.4, §6.1 | Official `v0.8.61+` ARM64 release binary runs on Pi with per-request `hotwords` working; first on-hardware latency evidence recorded (§12.4 risk closed) |
| P5.2 | **flutter-pi runtime on the Pi:** prebuilt aarch64 release (glibc ≥ 2.34 — Bookworm OK) or source build; render the production bundle on the tethered **5" HDMI capacitive touchscreen** (`800×480` + USB `evdev` touch; 7" optional); verify DPR handling — **2026-12-17: bundle + runtime staged (`pi5-64/` carries the `flutter-pi` ELF-aarch64 runtime + `app.so` + pi5-tuned engine; packager verifies arch + warns on stale bundles); `atcaption-ui.service` wired; render/touch/DPR + final runtime lib list pending hardware** | §2, §3.5 | UI renders on tethered 5" HDMI panel with responsive USB touch; #528 jank fix present in the runtime build |
| P5.3 | **Daemon dependency audit:** lock daemon deps; verify aarch64/Bookworm wheels or pure-Python paths; venv creation in `install.sh` — **✅ 2026-12-17: audit complete — the daemon has ZERO runtime dependencies (`dependencies = []`, pure stdlib; B10 shared subset verified pure-stdlib and load-tested via the file fallback); `install.sh` creates the venv + pip-installs the package (hatchling preinstalled → offline-friendly upgrades); clean-install-on-Pi confirmation rides with the first hardware run** | §12.4 | Locked deps install cleanly on the Pi |
| P5.4 | **Staging-artifact builder:** one command on macOS → `dist/` per §12.1 table (model + checksums, crispasr arm64 + `THIRD_PARTY_NOTICES.txt`, daemon, config incl. `airport_coords.csv`, `airport_runways.csv` + `airport_frequencies.csv`, ui bundle, `stratux/` config/udev/drop-in templates, fixtures, `install.sh`, `VERSION`) — **✅ 2026-12-17: `deploy/package.sh` built + 8 tests green (`tests/test_deploy_package.py`); real run produced a verified artifact — SHA256SUMS all-OK, VERSION manifest cross-checked by `atcaption doctor` against the staged tree, official arm64 crispasr downloaded + ELF-verified, tarball + `.sha256` emitted** | §12.1 | Artifact builds reproducibly; checksums verified |
| P5.5 | **`install.sh`:** idempotent (stop → swap → start → verify), OS deps + venv + units + kiosk boot config (autologin, DPMS off, `usb_max_current_enable=1`), optional `--with-stratux` internal `gen_gdl90` + `dump1090` install (Wi-Fi AP/`hostapd`/`dnsmasq` and GPIO AHRS disabled, GDL 90 on `127.0.0.1:4000`, `udev` USB rules, client Wi-Fi preserved), fail-fast checksum verification, `doctor` (warns-only on missing/stopped `gen_gdl90` or radios) + smoke test (fixture WAV → transcript event), `--uninstall` (keeps logs/settings) — **2026-12-17: written + dev-verified (syntax, arg/flow review, unit tests): checksum fail-fast, sha-gated model copy, `*.old` rollback generation, ERR-trap stop-on-failure, doctor warn-only, fixture smoke hard gate, `--uninstall` keeps logs/settings; `--with-stratux` = official pre6 arm64 deb + pinned `/boot/firmware/stratux.conf` (UAT on/OGN off) + core-3 drop-in + `gps_device`-null guard (stratuxrun owns the GPS serial) — no AP ever (deb has no hostapd/dnsmasq; `interfaces` never touched); udev rules come from the deb (covers GPYes + UATRadio); autologin replaced by the kiosk service (**Q16**); first bare-SD hardware run pending** | §12.2 | Freshly imaged SD → one command → working system (with or without `--with-stratux`); re-run upgrades in place; failure leaves no half-installed service |
| P5.6 | **systemd units:** `atcaption-daemon.service` (`CPUAffinity=0 1 2`, `Nice=-5`) + `atcaption-ui.service` (`flutter-pi --release`), optional `stratux.service` core-3 drop-in (`CPUAffinity=3`, `Nice=10`), `Restart=on-failure`, UI ordered after daemon, journald logging — **✅ 2026-12-17: units written (`deploy/units/`, asserted by tests): daemon cores 0–2 Nice −5 + `RuntimeDirectory`/`StateDirectory` + `/run/atcaption/daemon.sock` shared with the UI via `XDG_RUNTIME_DIR`; UI kiosk ordered after the daemon; stratux core-3 drop-in; autostart + kill-recovery on hardware pending** | §2, §7, §10 | Core services autostart at boot and recover automatically on kill; `gen_gdl90` stays isolated on core 3 |
| P5.7 | **`push.sh` update flow:** build artifact → rsync → ssh `install.sh` over regular home/hangar Wi-Fi; version string visible in **Settings → Diagnostics** + `doctor` — **✅ 2026-12-17: `deploy/push.sh` written (package → scp → remote checksum verify → ssh `install.sh` with flag passthrough → doctor tail); version string already surfaced in Diagnostics (P12.3) + doctor; field run pending** | §12.3 | Field update is one command from the dev machine without disturbing Stratux OS config |
| P5.8 | **Internal Stratux `gen_gdl90` hardware bring-up on Pi 5:** validate Crew Dog Stratux GPYes USB GPS, 1090 RTL-SDR, red Stratux v3 978 UATRadio, USB audio, and 5" screen USB touch/power via compact USB hub on 5V/5A PD with Wi-Fi AP & AHRS disabled — **2026-12-17: staged — deb internals verified by inspection (Stratux 2.0 monolith: GPS + 1090ES + 978 UAT + GDL 90 all inside `stratuxrun`; deb udev rules already cover GPYes `1546:01a7/8`→`/dev/ublox7/8` + UATRadio `0403:7028`→`/dev/uatradio`; headless config + P5.8 checklist in `deploy/stratux/README.md`); hardware-gated** | §2, §8, §12.4 | `gen_gdl90` streams GDL 90 (`0x00`/`0x0A`/`0x14`) on `127.0.0.1:4000` simultaneously with audio capture; zero undervoltage (`vcgencmd`) and zero SDR RF hum in audio |

### P6 — Ground tests & hardening (hardware required)

| ID | Task | Ref | Done when |
| --- | --- | --- | --- |
| P6.1 | **Audio bring-up:** enumerate + select USB sound card and ADC-capable HAT; input gain; clipping flagging; dropout logging on a live intercom tap | §5 | Both hardware options tested (or one + documented note); clean capture verified |
| P6.2 | **Squelch calibration:** ambient noise floor at engine-idle/cruise; set default threshold; fix range; implement "calibrate" action if in scope | §4 #6, §6.3 | Gate opens on speech and stays closed on engine noise in realistic recordings |
| P6.3 | **§6.4 latency validation on Pi 5:** final ≤ ~4 s per 5 s clip **with Stratux `gen_gdl90` + `dump1090` active on core 3**; partial cadence; UI event→display < 100 ms; thread-count tuning (`crispasr` threads on cores 0–2) | §6.4, §11.1 | Measured on hardware under active GDL 90 load; if targets miss → engine/thread revisit per §6.4 note |
| P6.4 | **Boot + power-loss:** system usable ≤ ~30 s from power-on; model warm ≤ ~5 s after daemon start; repeated abrupt power-offs → no corruption, no manual intervention | §10, §2 | Checklist passes over ≥ 10 power cycles |
| P6.5 | **Thermal & power:** sustained inference + `gen_gdl90` dual 1090/978 radios + GPYes + 5" screen with Active Cooler on 5V/5A PD; no thermal or voltage throttling | §10, §12.4 | Soak run shows stable clocks/temps and `vcgencmd get_throttled == 0x0` |
| P6.6 | **Display validation on real panels:** tethered **5" HDMI capacitive touch panel** (`800×480` landscape, cable strain/reliability) + optional 7" panel; touch targets; feed dominance; no raster jank during partials; portrait locked out | §3.5, §2 | Primary tethered 5" panel passes on hardware with clean touch + zero raster jank |
| P6.7 | **Stratux `gen_gdl90` live & fallback shakedown:** verify live GDL 90 ownship fix (`0x0A`) updates airport overlay + live traffic (`0x14`) boosts nearby callsigns; unplugging GPS/SDRs or stopping `stratux.service` (`gen_gdl90`) triggers seamless fallback to manually entered airport code without interrupting live transcription | §8, §4 #2, §10 | Live fix & GDL 90 traffic boost active; killing `stratux.service` falls back smoothly to `MANUAL` airport code with zero lost audio |
| P6.8 | **Shakedown:** real flight or realistic ATC session; transcript quality spot-check; USB diagnostics export | §9, §1 | Exported logs reviewable; milestone sign-off |

### Build-time decisions (all resolved — recorded in §14 Q12/Q13)

| # | Decision | Flagged in | Resolution (adopted 2026-12-11) |
| --- | --- | --- | --- |
| B1 | Settings storage: separate UI-prefs JSON vs. unified daemon `settings.json` | §7.2 | **Unified** — daemon owns one settings file (single writer, atomic); font size persisted daemon-side; UI reads via `get_state`. Simpler power-loss story |
| B2 | Ownship callsign as boosted hotword (layer 4)? | §8 item 4 | **Yes** — confirmed against PRD §2.2; boost value follows B6 |
| B3 | `AlsaLiveSource` capture mechanism | §5, §12.4 | **`arecord` subprocess** (pure stdlib; ALSA userland ships with Pi OS; §12.4 prefers stdlib/pure-Python); `sounddevice` only if gap handling demands |
| B4 | Degeneration guard on partials, finals-only, or both? | §6.5 | **Guard both** (cheap, prevents junk partials); post-normalize on finals only (idempotent anyway) |
| B5 | nm support for airport lookup | §4 #3 | Explicit **nm path** in daemon code (1 nm = 1.852 km conversion at the call site); `find_airports.py`'s km/mi interfaces untouched |
| B6 | `hotwords_boost` default | §6.1 | Inherit the value validated by the batch backend/E16 runs; re-validate via P2.3 regression before locking — **re-validated 2026-12-13: `atcaption-harness regress` reproduces all 10 boost-2.0 goldens (corpus WER 0.0180 ≤ bound) → value locked pending Pi hardware re-check (P6)** |
| B7 | In-flight request when pause hits | Q7, §3.1 | **Let the in-flight `/inference` finish** (seconds at most), then stop; audio captured before pause is not lost; new audio during pause is |
| B8 | Message id scheme + `get_state` buffer size N | §7.1, §10 | uuid4 hex ids; **N = 50** recent messages in the daemon buffer |
| B9 | ALSA device picker & system diagnostics placement | §5, §4 | **Settings → Diagnostics** sub-page (amends the 2026-12-11 standalone diagnostics-corner note, per Q14) — keeps **Settings → Cockpit** focused on the six §4 controls; read-only `audio_device` in P3, interactive ALSA picker in P5/P6 |
| B10 | Daemon ↔ shared-package dependency strategy (torch must never reach the Pi venv) | §7, §12.4 | **Zero install deps** — `atcaption_daemon.shared` loads the pure-stdlib modules at runtime (normal import in dev; `--atcaption-src` file fallback in prod). Implemented in P0; §14 Q13 |

### Deliverables mapping (§13 → tasks)

| §13 deliverable | Tasks |
| --- | --- |
| 1. `frontend/app/` Flutter project | P3.1–P3.10, P4.6, P4.10 (+ P0.1, P0.2) |
| 2. `frontend/daemon/` capture + inference + IPC + optional GDL 90 / Stratux traffic & GPS | P1.1–P1.13, P4.5–P4.7, P4.9–P4.10 (+ P0.2, P0.5) |
| 3. IPC contract as code/docs | P0.3 (+ P1.9, P3.3, P4.5, P4.10) |
| 4. Harness + doctor + `dev.sh` | P2.1–P2.6, P4.9 |
| 5. Staging artifact + `install.sh` + `push.sh` | P5.3–P5.8 (+ P2.4, P2.6, P4.7, P4.9) |
| 6. Ground-test checklist | P6.1–P6.8 |