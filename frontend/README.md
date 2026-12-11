# frontend/ — Raspberry Pi Production Pipeline (next stage)

This directory will hold the **production runtime** that runs on the Raspberry Pi
5: the live cockpit pipeline that turns headset-tap audio into highlighted ATC
transcripts. It is the next build stage (PRD Milestone 1–2).

> **Requirements:** see [REQUIREMENTS.md](REQUIREMENTS.md) for the Pi frontend
> requirements (Flutter UI + daemon architecture, settings, audio, diagnostics).
> It resolves the PRD's UI-framework open decision in favor of Flutter.

It is deliberately separate from `training/` (dev-time model tuning) and depends
only on the **shared** `src/atcaption` package + `config/` + the final model in
`releases/model/`.

## Planned pipeline (PRD §2, §4)

```
Headset tap -> USB audio (16 kHz mono)
   -> [energy gate, optional power-save]
   -> CrispASR (releases/model/model-q8_0.gguf, greedy) + hotword biasing
   -> degeneration guard (repetition-loop truncation)
   -> post-normalize (ATC digits, idempotent)
   -> regex highlighter (tail numbers, altitudes, runways, squawks, freqs)
   -> kiosk UI (Flutter, see REQUIREMENTS.md)
```

## What it reuses from the shared package

| Concern | Shared code |
| --- | --- |
| STT engine | `atcaption.transcribers.crispasr_backend` (+ `atcaption.transcribers.degeneration` guard) |
| Hotword biasing | `create_transcriber(backend="crispasr", hotwords_files=[...])` |
| Output post-normalization | `atcaption.normalize.post_normalize_transcript` |
| Location-aware airport overlays | `atcaption.airports` + `frontend/tools/find_airports.py` |
| Final model | `releases/model/model-q8_0.gguf` |

## Tools already here

- `tools/find_airports.py` — generate a location-derived airport hotword overlay
  from a GPS position (K nearest airports -> spoken names).
- `tools/build_airport_index.py` — (re)build `config/airport_coords.csv` from
  OurAirports (public domain). Run once per index refresh; the CSV is gitignored.

## Not yet built (next stage)

- Live audio capture + segmentation feeding CrispASR (no runtime VAD — the model
  chunks internally; PRD §2.1).
- Regex entity highlighter + kiosk UI.
- Hotword-profile switching (ownship tail number, facility presets).
- Pi 5 ARM64 bring-up: CrispASR ships Linux ARM64 CPU builds; verify the ~2–4 s
  per 5 s clip projection on physical hardware (PRD §6, Milestone 2).
