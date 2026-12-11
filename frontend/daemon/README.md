# atcaption-daemon

The ATCaption cockpit daemon (REQUIREMENTS.md §5–§9): audio capture, energy
gate, `crispasr --server` supervision, hotword overlays, diagnostics, and the
Unix-socket IPC server for the Flutter UI (§7).

**Design rules** (see `frontend/REQUIREMENTS.md`):

- **Dependency-light by design** (§12.4): stdlib-first, zero runtime
  dependencies today. The Pi daemon venv must never pull torch/transformers.
  Reused pure-stdlib pieces of the root `atcaption` package are loaded at
  runtime via `atcaption_daemon.shared` (strategy B10, §14).
- **One seam for platform code** (§7.3): `AudioSource` — `AlsaLiveSource` on
  the Pi, `FileReplaySource` anywhere (dev/test/CI). Everything downstream is
  identical on macOS and the Pi.
- **Inference is server-mode** (§6.1): the daemon supervises
  `crispasr --server` (model loaded once, stays warm) and POSTs gated clips
  with per-request hotwords and explicit `beam_size=1`.

## Layout

```
src/atcaption_daemon/
  __main__.py          CLI entrypoint (atcaption-daemon)
  shared.py            runtime loader for the shared atcaption pure-stdlib modules
  ipc/contract.py      wire contract (§7.1) — mirror of frontend/ipc/contract.json
  audio/               AudioSource seam (§7.3): base, wav_io, file_replay, gate (energy gate, §6.3)
  stt/                 supervisor.py (crispasr --server lifecycle, §6.1) +
                       server_backend.py (POST /inference client, per-request hotwords)
tests/                 pytest suites (contract, shared loader, audio, gate, stt)
tools/
  demo_replay.py       manual smoke: WAV → AudioSource → EnergyGate segmentation
  demo_server.py       manual smoke: live supervisor + backend vs the real binary
                       (ready timing, no-reload latency, kill -9 recovery, CLI parity)
```

The IPC wire format's single source of truth is
[`frontend/ipc/contract.json`](../ipc/contract.json); the Dart mirror lives in
[`frontend/app/lib/ipc/contract.dart`](../app/lib/ipc/contract.dart).

## Dev usage (macOS)

```sh
# from the repo root — provisions root + training + daemon in one .venv
uv sync --all-packages

# daemon dry run (P0 skeleton: reports the startup plan)
uv run atcaption-daemon --dry-run --source file:releases/atc_lora_dataset_v7/test/05b_MzeroA_IFR_demo_enroute_and_arrival_6_00_0013.wav

# tests
uv run --project frontend/daemon pytest

# manual smokes (also run under any system python3 ≥ 3.11 — stdlib only)
./frontend/daemon/tools/demo_replay.py --pacing 1.0   # gating on a real clip
./frontend/daemon/tools/demo_server.py                # full STT path vs real binary
```

## Status

P0 complete + P1.1–P1.4 done (REQUIREMENTS §15): entrypoint, shared-module
loader, IPC contract (45 tests), audio seam + `FileReplaySource`, energy gate,
`crispasr --server` supervisor + server-mode transcriber backend (55 more
tests; **100 total green**). The STT path is live-verified end to end on this
machine with `tools/demo_server.py`: spawn → ready (timing logged) → transcribe
(per-request hotwords, `beam_size=1` explicit) → kill -9 auto-recovery → CLI
batch parity. Next: P1.5 hotword stack manager, P1.7 output pipeline wiring.
