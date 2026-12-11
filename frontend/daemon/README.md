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
  __main__.py        CLI entrypoint (atcaption-daemon)
  shared.py          runtime loader for the shared atcaption pure-stdlib modules
  ipc/contract.py    wire contract (§7.1) — mirror of frontend/ipc/contract.json
tests/               pytest suites (contract golden samples + shared loader)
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
```

## Status

P0 complete + P1.1/P1.2 done (REQUIREMENTS §15): entrypoint, shared-module
loader, IPC contract (45 Python tests), audio seam + `FileReplaySource`,
energy gate (77 tests total green). Next: P1.3/P1.4 — `crispasr --server`
supervisor + server-mode transcriber backend.
