# atcaption_ui (Flutter)

The ATCaption cockpit UI — thin IPC client for the `atcaption-daemon`
(REQUIREMENTS.md §3–§4, §7). Flutter chosen so one codebase serves macOS
development and Raspberry Pi deployment (§2, §14 Q8).

## Toolchain (pinned — do not chase latest stable)

| Component | Version | Why |
| --- | --- | --- |
| Flutter SDK | **3.47.9** (`.fvmrc`, managed by [fvm](https://fvm.app)) | last 3.47.x; matches flutterpi_tool 0.13.0's compatibility window |
| flutterpi_tool | **0.13.0** (`flutter pub global activate flutterpi_tool`) | flutter-pi build/run/deploy tooling |
| Dart | 3.13.7 (bundled with Flutter 3.47.9) | — |

`flutterpi_tool` is deeply coupled to the Flutter SDK version — when upgrading
Flutter, check the flutterpi_tool changelog first (§2).

## Commands

```sh
# from this directory (fvm picks the pinned SDK from .fvmrc)
fvm flutter pub get
fvm flutter test                 # IPC contract suite vs frontend/ipc/contract.json golden samples
fvm flutter analyze
fvm flutter run -d macos         # dev loop against the local daemon (P2.5 dev.sh)

# Pi build (cross-compiles on the Mac; produces build/flutter-pi/pi5-64/)
fvm flutter pub global activate flutterpi_tool   # once per SDK
flutterpi_tool precache                             # once per machine
flutterpi_tool build --arch=arm64 --cpu=pi5 --release
```

The `pi5-64` bundle contains `app.so` (AOT snapshot), `libflutter_engine.so`
(pi5-tuned engine), the `flutter-pi` runtime, and assets — everything
`install.sh` needs for the UI (REQUIREMENTS §12.1).

## Structure

```
lib/
  ipc/contract.dart    IPC wire contract — mirror of frontend/ipc/contract.json
                       (Python side: frontend/daemon/src/atcaption_daemon/ipc/contract.py)
  main.dart            app entry (placeholder until P3 — cockpit UI lands there)
test/
  ipc_contract_test.dart   golden-sample suite shared with the Python side
```

## Constraints (from REQUIREMENTS §2–§3)

- **No pub.dev plugins with native code** — flutter-pi only supports
  embedder-implemented plugins. IPC = pure `dart:io` Unix sockets; prefs =
  `dart:io` JSON files (never `shared_preferences`).
- **Landscape only**, 5"–7" panels (800×480 worst case; DPR must not be
  assumed 1.0 — §3.5).
- Zero third-party dependencies unless explicitly justified.
