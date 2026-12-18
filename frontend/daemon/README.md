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
  launch.py            shared STT-stack wiring (supervisor + backend + version)
  runtime.py           DaemonRuntime: capture + inference worker, GPS churn rule,
                       recorder/latency wiring (§5/§8/§9)
  harness.py           atcaption-harness CLI (§11.2): replay, pacing, wire JSONL,
                       --socket, --latency-out; 'regress'/'doctor' subcommand dispatch
  regress.py           deterministic regression suite (P2.3): manifest goldens
                       diffed token-exactly + WER gate via the shared scorer
  doctor.py            atcaption-doctor (§11.4): 9-check environment self-check
                       (P2.4) — model/binary/hotwords/airports/settings/socket/
                       ALSA/VERSION; injectable DoctorConfig, exit 0/1
  latency.py           per-utterance latency rows + §6.4 reporting (P2.2)
  diaglog.py           DiagnosticRecorder (§9): WAV segments + transcripts/events JSONL
  gps.py               NMEA parsing/validity + serial/file/list feeds, churn rule
                       (standalone fallback; GDL 90 UDP:4000 primary planned in P4.5, §8)
  ipc/contract.py      wire contract (§7.1) — mirror of frontend/ipc/contract.json
  ipc/server.py        Unix-socket IPC server (§7)
  audio/               AudioSource seam (§7.3): base, wav_io, file_replay, alsa
                       (arecord subprocess, Pi), gate (energy gate, §6.3)
  stt/                 supervisor.py (crispasr --server lifecycle, §6.1) +
                       server_backend.py (POST /inference client, per-request hotwords)
  hotwords/            overlay.py (airport overlay + runway lookup, §8/P1.6) +
                       stack.py (four-layer decoder hotword stack; GDL 90 traffic
                       callsigns feed post-processing context, not the trie — §8)
  pipeline/            output.py (§6.5: guard → extensible postprocess plugin pipeline + runway data, B4 partial/final split)
  settings/            unified daemon settings store (§7.2/B1: atomic JSON, corrupt→defaults)
tests/                 pytest suites (contract, shared, audio, gate, stt, hotwords,
                       pipeline, settings, runtime, IPC, diaglog, gps, alsa, harness,
                       regress, doctor, dev_sh, fixture, latency) + committed test
                       assets (tests/assets/atc/; the §12.2 smoke fixture lives in
                       frontend/fixtures/)
reports/               latency-baseline-2026-12-13.{md,jsonl} — §6.4 dev baseline (P2.2;
                       the 12-12 baseline is superseded, kept for history)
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

# daemon dry run (reports the startup plan)
uv run atcaption-daemon --dry-run --source file:releases/atc_lora_dataset_v7/test/05b_MzeroA_IFR_demo_enroute_and_arrival_6_00_0013.wav

# tests
uv run --project frontend/daemon pytest

# headless harness (§11.2): replay a corpus at 1× and dump the §6.4 latency report
uv run --project frontend/daemon atcaption-harness \
  releases/atc_lora_dataset_v7/test --pacing 1.0 --latency-out /tmp/latency.jsonl

# deterministic regression suite (P2.3): diff the committed goldens, WER-gated
uv run --project frontend/daemon atcaption-harness regress

# environment self-check (P2.4, §11.4) — also: atcaption-daemon doctor /
# atcaption-harness doctor; --quick skips checksums + the binary probe
uv run --project frontend/daemon atcaption-doctor

# full-stack dev session (P2.5, §11.3) — repo root: daemon file-replay +
# Flutter UI in one command (--no-ui for daemon-only; --help for overrides)
./dev.sh

# manual smokes (also run under any system python3 ≥ 3.11 — stdlib only)
./frontend/daemon/tools/demo_replay.py --pacing 1.0   # gating on a real clip
./frontend/daemon/tools/demo_server.py                # full STT path vs real binary
```

## Status

P0 + P1 (13/13) + P2 complete (P2.1–P2.6; REQUIREMENTS §15): the full daemon core —
audio seam (ALSA + file replay), energy gate, STT supervisor + server-mode
backend, hotword stack + GPS-driven airport overlay, output pipeline, settings
store, IPC server, pause/resume, diagnostic logging (§9), GPS (§8) — plus the
test harness, the §6.4 latency baseline (`reports/latency-baseline-
2026-12-13.md`: 41 gate-capped utterances over the 266-clip corpus at 1×,
e2e p50 305 ms / p90 0.38 s on the dev machine, within the ≤ 4 s target;
Pi 5 hardware verification pending), the deterministic regression suite
(`atcaption-harness regress`: manifest goldens diffed token-exactly + WER
quality gate via the frozen shared scorer — green on a clean tree, red on
injected changes; `--update` re-baselines goldens), and the environment
self-check (`atcaption doctor`: 9 checks, exit 0 on macOS; every fail path
proven by synthetic broken environments), the full-stack dev launcher
(repo-root `../../dev.sh`), and the post-install smoke fixture
(`../fixtures/atc_smoke.wav`, byte-exact golden via the daemon path), plus the
extensible `atcaption.postprocess` + runway plugin wiring (`config/airport_runways.csv`),
`v9` regression baselines, and `queue_depth`/`queue_capacity`/`queue_dropped` IPC telemetry.
**470 tests green.**
Next: P4 is 13/14 done (`P4.9` release-train switchback blocked on official CrispASR `v0.8.61+` binaries); P5 Pi-packaging tooling is built + dev-verified (`deploy/` — operator manual: `deploy/README.md`), pending the first Pi hardware run.
