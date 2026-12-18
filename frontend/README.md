# frontend/ — Raspberry Pi Production Pipeline

This directory holds the **production runtime** for the Raspberry Pi 5: the
cockpit daemon that turns headset-tap audio into normalized, JSONL-streamed
transcripts and the Flutter kiosk UI that renders them.

> **Requirements & task tracker:** see [REQUIREMENTS.md](REQUIREMENTS.md) for
> the architecture, IPC wire contract, design tokens, and P0–P6 task list.

It is deliberately separate from `training/` (dev-time model tuning). The
daemon declares zero runtime install dependencies and loads only the
pure-stdlib shared pieces of `src/atcaption` (`normalize`, `postprocess`,
`degeneration`, `airports`, `wer`) via `atcaption_daemon.shared` (strategy B10
in [REQUIREMENTS.md](REQUIREMENTS.md) §14).

## Runtime pipeline (REQUIREMENTS §7, PRD §4)

```text
AudioSource (AlsaLiveSource on Pi via arecord / FileReplaySource in dev & CI, 16 kHz mono)
   -> EnergyGate (configurable squelch; no runtime VAD — CrispASR chunks internally)
   -> supervised crispasr --server (releases/model/model-q8_0.gguf, v9 warm in RAM)
      + POST /inference (beam_size=1 + 4-layer hotword stack: static + airport + ownship; GDL 90 traffic [P4.5] feeds post-processing context, not the trie)
   -> degeneration guard (repetition-loop truncation)
   -> extensible postprocess plugin pipeline (digits, AWOS, runway validation via config/airport_runways.csv)
   -> AF_UNIX JSONL IPC (frontend/ipc/contract.json) + optional internal Stratux gen_gdl90 (GDL 90 UDP:4000, fail-open -> manual airport fallback)
   -> Flutter kiosk UI (frontend/app/, flutter-pi on tethered 5" HDMI / macOS in dev)
      + regex entity highlighter (tail numbers, altitudes, runways, squawks, freqs)
```

## What it reuses from the shared package (`B10`)

| Concern | Shared code (loaded via `atcaption_daemon.shared`) |
| --- | --- |
| Output post-normalization & plugin pipeline | `atcaption.normalize.post_normalize_transcript`, `atcaption.postprocess` (+ `config/airport_runways.csv`) |
| Degeneration guard | `atcaption.transcribers.degeneration.guard_transcript` |
| Location-aware airport overlays | `atcaption.airports` (+ `frontend/tools/find_airports.py` logic) |
| Final model & base vocab | `releases/model/model-q8_0.gguf` (`v9`), `config/atc_hotwords.txt`, `config/aircraft_airlines_hotwords.txt` |
| Frozen WER scorer (`regress`) | `atcaption.wer` |

*(Live inference uses `crispasr --server` via `atcaption_daemon.stt` so the model
stays warm in RAM; `atcaption.transcribers.crispasr_backend` remains for
one-off batch CLI transcription only.)*

## Layout & Status

- [REQUIREMENTS.md](REQUIREMENTS.md) — requirements, resolved decisions (Q1–Q13, B1–B10), and P0–P6 task tracker.
- [ipc/contract.json](ipc/contract.json) — single-source-of-truth Unix-socket IPC wire schema and golden samples.
- [daemon/](daemon/README.md) — `atcaption-daemon` + `atcaption-harness` + `atcaption-doctor`: **P1 (13/13) and P2.1–P2.5 done** (ALSA + file replay, energy gate, `crispasr --server` supervisor/backend, hotword stack + GPS-driven airport overlay, output pipeline, atomic unified settings, IPC server, pause/resume, diagnostic logging, GPS, headless harness, §6.4 dev latency baseline, deterministic regression suite, environment self-check). The repo-root [`../dev.sh`](../dev.sh) launches the full dev stack (daemon file-replay + Flutter UI) in one command.
- [app/](app/README.md) — Flutter cockpit UI (`ATCaptionApp`) with pinned toolchain (Flutter 3.47.9 + `flutterpi_tool` 0.13.0, ARM64 `pi5-64/app.so` + macOS debug builds verified), AF_UNIX JSONL IPC client (`lib/ipc/client.dart`) + standalone `MockBackend`, dark cockpit feed + rich entity highlighting + `PROCESSING BLOCKED` queue-drop warning cards + fixed auto-scrolling, responsive 5"–7" landscape layout, and redesigned Settings sheet (Cockpit + Diagnostics) with an in-app QWERTY keyboard (**P3 10/10 done**, **83 Dart tests** green).
- [ui/sample_code.dart](ui/sample_code.dart) — visual design mock for the cockpit screen.
- [fixtures/](fixtures/) — `atc_smoke.wav` + `manifest.json`: the post-install smoke-test fixture (§12.1/§12.2); `install.sh` (P5) replays it through the daemon path after staging.
- `tools/` — `find_airports.py` (location-derived airport hotword overlay from GPS lat/lon) and `build_airport_index.py` (rebuilds `config/airport_coords.csv` from OurAirports).

**Next up (see [REQUIREMENTS.md](REQUIREMENTS.md) §15, `Draft v8`):** P0–P3 are complete (**470 daemon tests + 83 Dart tests** green). P4 (Mac full-stack integration & soak, Stratux `gen_gdl90` GDL 90 UDP:4000 listener + traffic-callsign post-processing context, live sensor-edge state push fix, and production CLI/shared-loader/doctor/threads readiness fixes) is **13/14 done** — remaining: the `P4.9` release-train switchback (blocked on official CrispASR `v0.8.61+` binaries). **P5** (Pi packaging, bare-SD-card scope) tooling is built + dev-verified (`deploy/package.sh` / `install.sh` / `push.sh`, manual: `deploy/README.md`, plan: `packaging_plan.md`) — pending the first Pi hardware run — then P6 (tethered 5" HDMI hardware bring-up and ground tests).
