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
fvm flutter test                 # 83 Dart tests: IPC contract, Unix socket client, highlighter, squelch, drop warnings, auto-scroll, responsive UI
fvm flutter analyze
fvm flutter run -d macos         # connects to daemon Unix socket (or --dart-define=ATCAPTION_MOCK=true for standalone mock)

# Pi build (cross-compiles on the Mac; produces build/flutter-pi/pi5-64/)
fvm flutter pub global activate flutterpi_tool   # once per SDK
flutterpi_tool precache                             # once per machine
fvm exec bash -c 'PATH="$HOME/.pub-cache/bin:$PATH" flutterpi_tool build --arch=arm64 --cpu=pi5 --release'
```

The `pi5-64` bundle contains `app.so` (AOT snapshot), `libflutter_engine.so`
(pi5-tuned engine), the `flutter-pi` runtime, and assets — everything
`install.sh` needs for the UI (REQUIREMENTS §12.1).

## Structure

```
lib/
  ipc/
    contract.dart              IPC wire contract — mirror of frontend/ipc/contract.json
    client.dart                AF_UNIX JSONL client (UnixSocketBackend + resolveSocketPath)
    mock_backend.dart          standalone mock backend (--dart-define=ATCAPTION_MOCK=true)
  state/
    cockpit_controller.dart    reactive state, 200-message cap, ack queue, settings sync
    squelch_scale.dart         log/dBFS (-54..-12 dBFS) <-> RMS mapping
  theme/
    tokens.dart                dark cockpit design tokens (§3.3)
  ui/
    cockpit_screen.dart        header, recovery banner, auto-scrolling transcript feed, bottom bar
    message_card.dart          UTC card, ownship badge, LIVE STREAM border, PROCESSING BLOCKED drop warnings
    transcript_highlighter.dart regex entity highlighter + UTC formatter
    settings_sheet.dart        Cockpit (6 settings) + Diagnostics tabs
    qwerty_keyboard.dart       in-app touch QWERTY keyboard (+ physical keyboard support)
  main.dart                    landscape lock + backend wiring
test/
  ipc_contract_test.dart       golden-sample suite shared with the Python side
  ipc_client_test.dart         AF_UNIX socket connect + reconnect + get_state restore
  transcript_highlighter_test.dart
  squelch_scale_test.dart
  cockpit_ui_test.dart         responsive 5"/7" landscape, feed, settings, recovery UX
  widget_test.dart             MockBackend smoke test
```

## Constraints (from REQUIREMENTS §2–§3)

- **No pub.dev plugins with native code** — flutter-pi only supports
  embedder-implemented plugins. IPC = pure `dart:io` Unix sockets; prefs =
  `dart:io` JSON files (never `shared_preferences`).
- **Landscape only**, 5"–7" panels (primary target: tethered 5" HDMI 800×480 capacitive touch; DPR must not be
  assumed 1.0 — §3.5).
- Zero third-party dependencies unless explicitly justified.
