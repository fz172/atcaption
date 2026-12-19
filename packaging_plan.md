# Phase 5 packaging plan — bare SD card → working cockpit Pi

**Status:** APPROVED + BUILT (2026-12-17) — tooling implemented per §12 commit
sequence, dev-verified (tests + real artifact run); hardware runs pending.
First ship-ready artifact: `dist/atcaption-pi-6bfe590+v9.tar.gz` (fresh UI
bundle via `--build-ui`, official CrispASR v0.8.60 arm64, v9 model,
SHA256SUMS verified, doctor cross-checks the VERSION manifest against the
staged tree). Operator manual: `deploy/README.md`.
**Scope (user-directed):** assume we start from a completely bare SD card. The plan
covers installing the OS, drivers/dependencies, daemons, UI, and sensor stack — and
spells out every step that **cannot** be automated as an explicit manual procedure.

All facts below were verified on the dev machine on 2026-12-17 (versions, URLs,
binary assets, CLI flags, file paths). Nothing here is speculative except the items
explicitly marked *hardware validation*.

---

## 1. Target system

| Item | Value | Why |
| --- | --- | --- |
| Hardware | Raspberry Pi 5 (4/8 GB) + 5" HDMI touch, Stratux USB sensor stack | §12.4, Q15 |
| OS | **Raspberry Pi OS Lite 64-bit (Bookworm)** | flutter-pi renders via DRM/KMS — no X11/Wayland/desktop needed (§2); Lite keeps the image small and the attack surface minimal. glibc 2.36 ≥ 2.34 required by flutter-pi (§12.4 ✓). Python 3.11 in-repo ✓ |
| Power | 5 V/5 A USB-C PD + `usb_max_current_enable=1` | §12.4 (5 USB devices on 4 ports) |
| Network | Wi-Fi client mode (home/hangar) — SSH + updates | Q15 (no Stratux AP) |
| SD card | ≥ 8 GB high-endurance | §12.4 (bundle ≈ 560 MB, installed ≈ 1.2 GB) |

## 2. What runs on the Pi (end state)

```
systemd
├── atcaption-daemon.service   capture(ALSA) → energy gate → hotword stack →
│                              crispasr --server (v9 q8_0, supervised) →
│                              post-process → IPC /run/atcaption/daemon.sock
│                              CPUAffinity=0-2  Nice=-5  (§12.4 core plan)
├── atcaption-ui.service       flutter-pi --release (kiosk, DRM/KMS, evdev touch)
│                              After=atcaption-daemon.service, Restart=on-failure
└── stratux.service            (optional --with-stratux) gen_gdl90 + dump1090 →
    └── 10-atcaption-core3     GDL 90 UDP 127.0.0.1:4000
        (drop-in)              CPUAffinity=3  Nice=10
```

Install root `/opt/atcaption/`, state/logs `/var/lib/atcaption/`, run dir
`/run/atcaption/` (systemd `RuntimeDirectory=`), dedicated system user `atcaption`
(groups `audio video render input dialout`, nologin shell).

## 3. Pinned facts (verified 2026-12-17)

| Component | Fact |
| --- | --- |
| Model | `releases/model/model-q8_0.gguf` — v9, 504,498,240 bytes (only q8_0 ships; f16 excluded) |
| CrispASR | Official release **v0.8.61** (2026-12-18, incl. #689) ships `crispasr-linux-arm64.tar.gz` (30,906,736 B; sha256 verified against the GitHub digest). Packager defaults to `latest` (resolves to v0.8.61), pin overridable |
| Daemon | `frontend/daemon/` — **zero runtime dependencies** (pyproject `dependencies = []`), Python ≥3.11,<3.13; entrypoints `atcaption-daemon` / `atcaption-harness` / `atcaption-doctor` |
| Shared code | B10 file-fallback (`ATCAPTION_SRC`): `normalize.py`, `wer.py`, `airports.py`, `transcribers/degeneration.py`, `postprocess/` (base, reranker, 12 plugins) — all pure stdlib (verified) |
| Config | `config/`: `atc_hotwords.txt`, `aircraft_airlines_hotwords.txt`, `airport_coords.csv`, `airport_runways.csv`, `airport_frequencies.csv` (note: `airport_coords.csv` is gitignored/generated — packager requires it present locally) |
| UI | `flutterpi_tool build --arch=arm64 --cpu=pi5 --release` → `frontend/app/build/flutter-pi/pi5-64/` (gitignored): `flutter-pi` runtime (ELF aarch64 ✓), `app.so`, `libflutter_engine.so` (pi5-tuned), assets. **Current bundle is stale** (app.so 12-13 vs UI changes landed 12-15: drop-warning cards, auto-scroll fix) → must rebuild before first real artifact |
| Socket | daemon default `$XDG_RUNTIME_DIR/atcaption/daemon.sock`; Dart client resolves the same (or `--dart-define=ATCAPTION_SOCKET`) |
| Settings | `settings.json` (daemon owns; `{}` → safe defaults: squelch 0.0063, GDL 90 on 127.0.0.1:4000, font 24) |
| Logs | `/var/lib/atcaption/logs` default on Linux (§9); `transcripts.jsonl` one line per final |
| Smoke fixture | `frontend/fixtures/atc_smoke.wav` — golden `"42, climb and maintain 15,000."` (WER 0.0, verified via daemon path) |
| Stratux | Official release **v2.0-pre6** ships `stratux-2.0-pre6-arm64.deb` (2026-10-21, 82 MB). **Deb internals verified 2026-12-17** (downloaded + unpacked + source-inspected): Stratux 2.0 is a monolith — `stratuxrun` inlines GPS ingestion (`main/gps.go`, u-blox serial), 1090ES (spawns/monitors `bin/dump1090`, `main/sdr.go`), 978 UAT decode (`libdump978.so` via librtlsdr, cgo), and GDL 90 output on UDP :4000 + BLE (`main/gen_gdl90.go`). **There is no standalone GPS+ADS-B→GDL 90 package.** Depends: `libncurses6, librtlsdr0` only — **no hostapd/dnsmasq**; the Wi-Fi AP only activates if `/etc/network/interfaces` is manually wired to `stratux-wifi.sh` (deb never does). Runtime config: `/boot/firmware/stratux.conf` (default `{"UAT_Enabled": true, "OGN_Enabled": false}`). Shipped udev rules already cover the target hardware: GPYes GPS = u-blox `1546:01a7/01a8` → `/dev/ublox7/8`; red UATRadio = FTDI `0403:7028` → `/dev/uatradio`. Web UI is in-process (`http.FileServer`, mgmt port) — inert in client mode, not a separate service. postinst enables `stratux` + `stratux_fancontrol` |
| Boot config | Bookworm: `/boot/firmware/cmdline.txt` (+`consoleblank=0`), `/boot/firmware/config.txt` (+`usb_max_current_enable=1`, Pi 5 only) |

## 4. Staging artifact layout (§12.1)

`deploy/package.sh` (one command on macOS) produces `dist/atcaption-pi/` +
`dist/atcaption-pi-<version>.tar.gz` + tarball sha256:

```
atcaption-pi/
├── VERSION                  # deploy/version.py manifest (git sha, model version, checksums)
├── SHA256SUMS               # model, crispasr, app.so, flutter-pi, fixture, config/*
├── install.sh               # the one command (runs on the Pi)
├── model/
│   ├── model-q8_0.gguf      # v9
│   ├── train_summary.json
│   └── README.md
├── bin/
│   ├── crispasr             # from crispasr-linux-arm64.tar.gz (ELF aarch64 verified)
│   └── THIRD_PARTY_NOTICES.txt   # upstream notices copied out of the tarball
├── daemon/                  # pyproject.toml + src/atcaption_daemon (pip-installed into venv)
├── shared/atcaption/        # B10 light subset → ATCAPTION_SRC (never the root dist)
├── config/                  # 5 hotword/airport files
├── ui/                      # whole pi5-64 bundle (runtime + app.so + engine + assets)
├── fixtures/                # atc_smoke.wav + manifest.json (post-install smoke)
├── systemd/
│   ├── atcaption-daemon.service
│   ├── atcaption-ui.service
│   └── stratux-core3.conf   # drop-in for stratux.service (--with-stratux)
└── stratux/
    └── README.md            # --with-stratux procedure + P5.8 validation checklist
                             # (no custom udev rules needed — the stratux deb ships
                             #  rules for GPYes u-blox GPS + FTDI UATRadio; verified)
```

`package.sh` flags: `--out`, `--no-tar`, `--crispasr-tag <tag|latest>`,
`--crispasr-bin <path>` (offline/local), `--model <path>`, `--ui-dir <path>`,
`--build-ui` (run the flutterpi_tool build first), `--skip-arch-check`, `--dry-run`.
crispasr tarballs cache in `deploy/.cache/` keyed by tag (with sha256 sidecar).
Arch check: `file` must report `ELF … ARM aarch64` for `bin/crispasr`, `ui/flutter-pi`,
`ui/app.so` (skippable for dev/test runs).

## 5. `install.sh` design (§12.2 / P5.5)

Usage on the Pi: `sudo ./install.sh [--bundle DIR] [--with-stratux] [--trim-stratux]
[--no-stratux-fan] [--no-ui] [--skip-apt] [--skip-smoke] [--service-user NAME]
[--uninstall]`

Execution order (every step idempotent; re-run = upgrade in place):

1. **Guards** — Linux aarch64 (hard fail otherwise); Bookworm family (warn, don't
   fail, on other Debian derivatives); bundle presence + `VERSION` parseable.
2. **Checksum verify (fail-fast)** — `sha256sum -c SHA256SUMS` inside the bundle;
   any mismatch aborts before anything is touched.
3. **OS deps** (skippable `--skip-apt`) — `python3-venv alsa-utils libdrm2
   libegl1 libgles2 libgbm1 libevdev2` (+ `curl ca-certificates` when
   `--with-stratux`). *flutter-pi runtime lib list is provisional — P5.2 hardware
   check finalizes it.*
4. **Service user** — system user `atcaption` (nologin), groups
   `audio video render input dialout`.
5. **Artifacts (checksum-gated swap)** — stage into `*.new`, then atomic
   `mv` swap; keep exactly one previous generation at `*.old` for manual
   rollback. Model (504 MB) copied only when its sha256 differs or is absent.
   venv: `python3 -m venv /opt/atcaption/daemon/venv` +
   `pip install /opt/atcaption/daemon` (zero-dep package; needs network once for
   the hatchling build backend — documented; re-runs hit pip's cache).
   Config/shared/fixtures overwritten unconditionally (repo-truth); `ui/` swapped
   as a unit. Seed `/var/lib/atcaption/settings.json` = `{}` only if absent
   (never clobber field settings).
6. **systemd** — install 2 units + (with stratux) the core-3 drop-in;
   `daemon-reload`; `enable --now atcaption-daemon` (+ `atcaption-ui` unless
   `--no-ui`). Units as drafted in §6.
7. **Kiosk/boot config (idempotent append)** — `consoleblank=0` →
   `/boot/firmware/cmdline.txt`; `usb_max_current_enable=1` →
   `/boot/firmware/config.txt` (Pi 5 only, detected via device-tree model).
   Print "reboot required for boot-config changes".
   **Deviation from §12.2 wording:** no console/getty autologin — the kiosk
   *service* owns the display instead (no login prompt on the cockpit screen,
   strictly better for a flight device). Proposed as decision-log entry **Q16**.
8. **udev** — install `91-stratux-usb.rules`, `udevadm control --reload`
   (harmless without radios; helps USB audio/GPS naming too).
9. **`--with-stratux` (optional)** — install the official `stratux-2.0-pre6-arm64.deb`
   (pinned constant, override `--stratux-deb`; deps `libncurses6 librtlsdr0` resolve
   from apt). Then, all idempotent:
   - write/merge `/boot/firmware/stratux.conf` → `{"UAT_Enabled": true,
     "OGN_Enabled": false}` (preserves any other keys the field device set);
   - install the core-3 drop-in (`stratux.service.d/10-atcaption-core3.conf`);
   - **never enable the AP**: don't touch `/etc/network/interfaces`, don't install
     hostapd/dnsmasq (the deb has no such deps — verified);
   - when stratux is present, ensure the daemon's `settings.gps_device` stays `null`
     (stratuxrun owns the u-blox serial; ownship position arrives via GDL 90 `0x0A` —
     installing both owners on one serial port would conflict);
   - optional `--trim-stratux`: remove `www/`, `mapdata/`, `ogn/`, `softrf/` dead
     weight (~50 MB; UI-only assets — the GDL 90 path doesn't touch them);
   - `stratux_fancontrol` (enabled by the deb's postinst): **kept by default** (Pi 5
     in a sealed cockpit box runs hot); `--no-stratux-fan` masks it.
   Radios + GDL 90 output validation stays a **P5.8 hardware checklist**
   (`deploy/stratux/README.md`). The Stratux web UI stays installed but inert
   (client mode, nothing connects); optional firewall block of the mgmt port
   documented, not enforced by default.
10. **Wait for daemon** — poll `/run/atcaption/daemon.sock` + `is-active` (≤ 60 s).
11. **`atcaption doctor`** — full production flags (`--model --crispasr-bin --config
    --config-dir --atcaption-src --socket --version-file`). Output printed;
    non-zero is a **warning banner, not fatal** (missing USB audio/radios must not
    brick an install; §12.2 says gdl90/radio are warn-only).
12. **Smoke test (hard gate)** — replay the bundled fixture through the *real
    daemon path*: `atcaption-daemon --source file:fixtures/atc_smoke.wav --pacing 0`
    with the production model/binary/config flags, temp socket + logs; then grep
    `transcripts.jsonl` for the manifest's `expected_text`
    (`"42, climb and maintain 15,000."`). No golden → install fails (exit 1) with
    rollback hint. (`atcaption-harness` lacks `--config-dir`, so the daemon
    itself is the smoke vehicle — same pipeline it wraps.)
13. **Summary print** — version string, service states, doctor highlights,
    next steps (reboot for boot config; attach display; Manual Airport Code
    fallback until GPS/GDL 90 is live; P5.8 checklist pointer).
14. **Failure handling** — step tracker + `ERR` trap: stop any started units,
    never leave a half-installed service running, point at `*.old` rollback.
15. **`--uninstall`** — stop/disable/remove units + drop-ins, `rm -rf
    /opt/atcaption`; **keeps** `/var/lib/atcaption` (logs + settings), the service
    user, udev rules, and apt packages (printed).

## 6. systemd units (drafts)

`atcaption-daemon.service`: `User=atcaption`, `SupplementaryGroups=audio video
input dialout`, `RuntimeDirectory=atcaption`, `StateDirectory=atcaption`,
`Environment=XDG_RUNTIME_DIR=/run`, `ExecStart=…/venv/bin/atcaption-daemon --source
alsa --socket /run/atcaption/daemon.sock --model … --crispasr-bin … --config
/var/lib/atcaption/settings.json --config-dir /opt/atcaption/config --atcaption-src
/opt/atcaption/shared --crispasr-threads 3`, `Restart=on-failure RestartSec=2`,
`CPUAffinity=0-2`, `Nice=-5`, `WantedBy=multi-user.target`.

`atcaption-ui.service`: `User=atcaption`, `SupplementaryGroups=video render input`,
`Environment=XDG_RUNTIME_DIR=/run` (Dart resolves
`$XDG_RUNTIME_DIR/atcaption/daemon.sock`), `ExecStart=/opt/atcaption/ui/flutter-pi
--release /opt/atcaption/ui`, `After/Wants=atcaption-daemon.service`,
`Restart=on-failure RestartSec=2`.

`stratux-core3.conf` (drop-in): `[Service] CPUAffinity=3` + `Nice=10`.

*Note:* socket sharing works because both units declare `RuntimeDirectory=atcaption`
(same dir, owner user) and the UI resolves the socket from `XDG_RUNTIME_DIR=/run`.

## 7. `push.sh` update flow (§12.3 / P5.7)

`./deploy/push.sh [user@host] [install-flags…]` (default host `pi@atcaption.local`):
`package.sh` → `scp` tarball → `ssh` extract to `~/atcaption-push` →
`sudo ./install.sh <flags>` → print doctor tail + version. Field update is one
command over regular client Wi-Fi; never touches OS-level Stratux packages unless
`--with-stratux` is passed through.

## 8. Manual steps (cannot be automated) — full list

1. **Flash the OS** (physical, on the dev machine): download *Raspberry Pi OS Lite
   64-bit (Bookworm)* from raspberrypi.com/software; write with **Raspberry Pi
   Imager** using **OS customization**: hostname `atcaption`, enable SSH
   (password auth), create the login user, Wi-Fi SSID + password + country, locale.
   (Imager customization *is* the OS-install automation; everything after first
   boot is scripted.)
2. **Hardware assembly** (§12.4): 5 V/5 A PD supply; compact hub for GPYes GPS +
   978 UATRadio + USB audio; 1090 SDR + 5" screen on Pi ports; 3.5 mm ground-loop
   isolator on audio; micro-HDMI + USB touch to the Pi.
3. **First `ssh` + sudo password** — the imager-set user must be able to `sudo`
   (push.sh/install.sh need it; passwordless sudo optional).
4. **Audio device selection when >1 USB capture card** — doctor lists devices;
   pick via `/var/lib/atcaption/settings.json` → `audio_device` (UI shows it
   read-only until P6). Single-card installs need nothing.
5. **Manual Airport Code** on first run until GPS/GDL 90 is live (Settings →
   Cockpit) — by design (Q15 fail-open fallback).
6. **`--with-stratux` validation (P5.8)** — confirm radios enumerate (`lsusb`:
   RTL-SDR `0bda`, UATRadio `0403:7028` → `/dev/uatradio`, GPYes `1546:01a7/8` →
   `/dev/ublox7/8`), `gen_gdl90` streams `0x00/0x0A/0x14` on `127.0.0.1:4000`
   (check via the daemon's `get_state` → `gdl90_available` + traffic count),
   `vcgencmd` shows zero undervoltage, no SDR RF hum in audio. (The Stratux web UI
   may be present but is inert; optionally firewall the mgmt port.)
7. **5" panel verification (P5.2)** — render, touch, DPR on the tethered panel.

Everything else — apt deps, user, venv, artifacts, units, boot config, udev,
doctor, smoke test — is inside `install.sh`.

## 9. Testing strategy (what's provable on macOS today)

| Check | Where |
| --- | --- |
| `deploy/tests/test_deploy_package.py`: bundle layout, VERSION manifest, SHA256SUMS verify, shared-subset loads all 5 B10 modules via `ATCAPTION_SRC` (subprocess outside repo), `bash -n` all scripts, unit-file sanity | dev machine, fast, no network (fake crispasr/model/ui inputs) |
| Real `package.sh` run: download official arm64 tarball, stage v9 model, verify checksums + `file` arch checks; run `atcaption-doctor` against the staged tree (ALSA check will warn on macOS — expected) | dev machine |
| `install.sh` full flow | **Pi hardware** (first bare-SD install = P6 gate); `bash -n` + review only until then |
| flutter-pi runtime lib list, kiosk render, supervisor behavior, latency on Pi | P5.1/P5.2/P5.8 hardware checklist |

## 10. Task mapping (P5.1–P5.8) + honest status after this work

| Task | After Phase 5 build | Remaining |
| --- | --- | --- |
| P5.1 ARM64 early check | Packager wired to official `crispasr-linux-arm64.tar.gz` (v0.8.61 latest incl. #689; switchback done 2026-12-18) | run `--server` on Pi + first on-hardware latency (§6.4) |
| P5.2 flutter-pi runtime | Bundle + runtime staged; UI unit wired | render/touch/DPR on the 5" panel; finalize runtime lib list |
| P5.3 Daemon dep audit | **Done**: zero runtime deps verified; venv+pip in install.sh | confirm clean install on Pi |
| P5.4 Staging builder | **Done** (this plan's §4/§9) | — |
| P5.5 install.sh | **Written** (idempotent, stratux optional, doctor+smoke, uninstall) | first bare-SD hardware run |
| P5.6 systemd units | **Written** (daemon/UI/core-3 drop-in per §12.4 CPU plan) | autostart + kill-recovery on Pi |
| P5.7 push.sh | **Written** | field update over real hangar Wi-Fi |
| P5.8 Stratux hardware bring-up | deb path + headless config (`/boot/firmware/stratux.conf`) + core-3 drop-in + checklist staged; deb internals verified (deps, udev coverage, config location) | fully hardware-gated |

Docs updates with the code: REQUIREMENTS P5 rows + dashboard, new decision-log
**Q16** (kiosk service replaces console autologin), `deploy/README.md` (the manual
procedure above, productized), root/frontend README pointers.

## 11. Open questions for review

1. **OS choice** — Lite 64-bit Bookworm confirmed? (vs Desktop: unnecessary, larger.)
2. **Kiosk boot deviation (Q16)** — kiosk systemd service owns the display; no
   getty autologin (§12.2 says "console autologin"). OK to log as Q16?
3. **Service user** — dedicated `atcaption` system user (recommended: clean
   permissions, no shell) vs running services as the imager-created user?
4. **UI bundle freshness** — `package.sh` default: use existing bundle **with a
   staleness warning** (app.so older than newest `lib/` file); `--build-ui` forces
   the rebuild. Current bundle is stale (12-13) → first real artifact should use
   `--build-ui`. OK?
5. **crispasr tag** — default `latest` (resolves to v0.8.60 today), `--crispasr-tag`
   to pin; P5.1 wording accepts v0.8.60 for hardware bring-up with the v0.8.61+
   switchback tracked separately (P4.9). OK?
6. **`--with-stratux` — RESOLVED by deb inspection (2026-12-17), confirm:** the deb
   *is* the GPS+ADS-B→GDL 90 engine (Stratux 2.0 monolith: GPS, 1090ES, 978 UAT,
   GDL 90 all inside `stratuxrun`; no standalone alternative exists). The parts you
   don't want are passengers: no hostapd/dnsmasq deps (AP never activates unless
   manually wired — we never wire it), no AHRS hardware (emits nothing), OGN off by
   default, AIS needs an SDR we don't have, UI is in-process and inert (optionally
   firewalled/trimmed). The rejected alternative (skip Stratux: Debian `dump1090` +
   a custom Beast→GDL 90 bridge) would lose 978 UAT traffic (FIS-B/TIS-B/UAT-only
   aircraft), strand the red UATRadio (its only decoder is `libdump978.so` inside
   `stratuxrun`), and add a bespoke bridge to maintain. **Recommendation: install
   the deb, headless config as in §5.9.** Also confirm: keep `stratux_fancontrol`
   by default, `--trim-stratux` optional.
7. **Network on first install** — apt + one pip build-backend fetch are required
   (documented; `--skip-apt` for offline re-runs once bootstrapped). OK?
8. **Smoke vehicle** — daemon file-replay + `transcripts.jsonl` golden grep (hard
   gate). Harness lacks `--config-dir`; adding it later is optional polish. OK?

## 12. Proposed commit sequence (after plan approval)

1. `deploy/units/` + `deploy/stratux/` templates (no logic).
2. `deploy/package.sh` + `deploy/tests/test_deploy_package.py` (packager + tests).
3. `deploy/install.sh` + `deploy/push.sh`.
4. `deploy/README.md` + REQUIREMENTS/dashboard/Q16 + root README pointer.
5. Real packaging run on the dev machine (artifact + checksums + doctor pass).