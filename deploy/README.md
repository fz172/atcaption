# ATCaption on a bare Raspberry Pi 5 — deployment manual

REQUIREMENTS §12 / Phase 5. This is the operator procedure: **SD card with
nothing on it → working cockpit Pi**. Design rationale: `packaging_plan.md`
(repo root); packaging internals: `deploy/package.sh` (§12.1 builder),
`deploy/install.sh` (§12.2 installer), `deploy/push.sh` (§12.3 updates).

**Target OS:** Raspberry Pi OS **Lite 64-bit (Bookworm)**. No desktop is needed
or wanted — the UI renders via DRM/KMS through `flutter-pi` (§2), and the kiosk
systemd service owns the display (decision **Q16**: no console autologin, no
login prompt on the cockpit screen).

---

## 1. Quick path (once the OS is on the card)

On the **dev machine** (repo checkout, everything built):

```sh
./deploy/push.sh user@atcaption.local            # core install
./deploy/push.sh user@atcaption.local --with-stratux   # + GPS/ADS-B → GDL 90
```

That single command builds the artifact, copies it to the Pi, verifies the
transfer checksum, and runs `install.sh` there. Everything else is automatic
(apt deps, service user, venv, artifacts, systemd units, boot config, doctor,
smoke test). When it prints `install complete`, reboot once (boot config) and
the cockpit is live.

Manual equivalent (no push.sh): `scp` the `dist/atcaption-pi-*.tar.gz` to the
Pi, `tar xzf` it, `sudo ./install.sh`.

## 2. Manual steps — what cannot be automated

These require a human; everything after step 4 is scripted.

1. **Download the OS image.** Raspberry Pi OS **Lite 64-bit (Bookworm)** from
   raspberrypi.com/software (or the direct `.img.xz` link the page offers).
2. **Flash the SD card** (≥ 8 GB, high-endurance preferred — §12.4) with
   **Raspberry Pi Imager**, using its **OS customization** (the gear icon) —
   this *is* the OS-install automation:
   - hostname: `atcaption`
   - enable SSH (password authentication)
   - create your login user + password (any name; it only needs `sudo`)
   - Wi-Fi SSID + password + your country (client mode — no Stratux AP, Q15)
   - locale settings of your choice
3. **Assemble the hardware** (§12.4 power plan): 5 V/5 A USB-C PD supply;
   compact USB hub for the GPYes GPS + 978 UATRadio + USB audio; 1090 SDR and
   the 5" screen on the Pi's own ports; 3.5 mm ground-loop isolator on the
   audio line; micro-HDMI + USB touch/power to the 5" panel.
4. **First boot + SSH.** Insert the card, power the Pi, wait ~1–2 min, then
   `ssh user@atcaption.local` (or find its IP via your router). Confirm
   `sudo -v` works (you'll need it for the installer).
5. **Attach the radios/audio/screen** (or do it after install — `doctor`
   re-checks any time).

## 3. What `install.sh` does (on the Pi, as root/sudo)

| Step | Detail |
| --- | --- |
| Guards | Linux aarch64; warns on non-Bookworm |
| Checksums | `sha256sum -c SHA256SUMS` — fail-fast before anything is touched |
| apt | `python3-venv alsa-utils libdrm2 libegl1 libgles2 libgbm1 libevdev2` (UI runtime lib list finalized by the P5.2 hardware check) |
| User | system user `atcaption` (nologin; groups audio/video/render/input/dialout) |
| Artifacts | staged into `/opt/atcaption/` with atomic `*.new`→`*.old` swaps; the 504 MB model is copied **only when its sha256 changes**; one previous generation kept for rollback |
| venv | `python3 -m venv` + pip install of the zero-dependency daemon package (hatchling preinstalled so upgrades work offline) |
| systemd | `atcaption-daemon.service` (cores 0–2, Nice −5) + `atcaption-ui.service` (flutter-pi kiosk); `--with-stratux` adds the core-3 drop-in |
| Stratux | `--with-stratux`: official `stratux-2.0-pre6-arm64.deb`, `/boot/firmware/stratux.conf` pinned `{UAT_Enabled: true, OGN_Enabled: false}`, core-3 isolation, daemon `gps_device` forced null (stratuxrun owns the GPS serial; ownship arrives via GDL 90 `0x0A`). **No AP ever** — the deb has no hostapd/dnsmasq and `interfaces` is never touched. See `stratux/README.md` |
| Boot config | `consoleblank=0` (cmdline.txt) + `usb_max_current_enable=1` (config.txt, Pi 5) — idempotent; **reboot to apply** |
| doctor | full production-flag run; issues are a **warning banner, not fatal** (missing USB audio/radios must not brick an install) |
| Smoke test | **hard gate** (§12.2): the bundled fixture WAV replays through the real daemon path; the golden transcript `42, climb and maintain 15,000.` must arrive in `transcripts.jsonl`, or the install fails |

Flags: `--with-stratux` · `--trim-stratux` (drop Stratux UI assets) ·
`--no-stratux-fan` · `--stratux-deb <path|url>` · `--no-ui` · `--skip-apt` ·
`--skip-smoke` (not recommended) · `--service-user <name>` · `--uninstall`
(keeps `/var/lib/atcaption` logs+settings, the user, and apt packages; Stratux
removal is a separate `dpkg -r stratux` — see `stratux/README.md`).

Re-running `install.sh` (or `push.sh`) **upgrades in place**: stop → swap →
start → verify. A failed install stops any started units and points at the
`/opt/atcaption/*.old` rollback generation.

## 4. First-run configuration (UI)

- **No GPS/GDL 90 yet?** Set the **Manual Airport Code** (Settings → Cockpit) —
  the mandatory fail-open fallback (Q15). Everything else runs with defaults
  (squelch 0.0063 ≈ −44 dBFS, GDL 90 listener on `127.0.0.1:4000`, font 24).
- **Multiple USB audio cards:** `atcaption-doctor` lists devices; pick the
  capture device in `/var/lib/atcaption/settings.json` (`audio_device`) — the
  UI shows it read-only until P6.
- **Settings → Diagnostics** shows the version string (git sha + model version)
  — that's how field devices stay identifiable (§12.3).

## 5. Field updates

```sh
./deploy/push.sh user@atcaption.local [install.sh flags…]
```

Builds a fresh artifact → scp → remote checksum verify → `sudo install.sh` →
doctor tail. Model re-copy is checksum-gated, so routine UI/daemon updates skip
the 504 MB transfer. Runs over regular client Wi-Fi; never touches OS-level
Stratux packages unless `--with-stratux` is passed.

## 6. Troubleshooting

| Symptom | First move |
| --- | --- |
| Install failed | The error names the step; failed installs stop services automatically. Rollback: `sudo mv /opt/atcaption.old /opt/atcaption` (one generation kept) |
| Daemon down | `journalctl -u atcaption-daemon -n 50` · `atcaption-doctor` (full flags in the install summary) |
| UI black | `journalctl -u atcaption-ui -n 50`; check `/dev/dri` perms (user in video/render); P5.2 checklist |
| No traffic/ownship | `atcaption-doctor` GDL 90 probe · with radios: `stratux/README.md` P5.8 checklist · without: Manual Airport Code |
| Audio | `arecord -l` (alsa-utils installed by the installer); doctor's ALSA check; isolator/hub power per §12.4 |
| Smoke re-run | `sudo /opt/atcaption/daemon/venv/bin/atcaption-harness /opt/atcaption/fixtures/atc_smoke.wav --pacing fast --strict` (needs the production `--model/--crispasr-bin/--config-dir/--atcaption-src` flags as in the unit) |
| Logs | `/var/lib/atcaption/logs` (§9 rolling, 512 MB cap; `transcripts.jsonl` = one line per final) |

## 7. Hardware validation checklists (first boot with hardware)

These are the P5/P6 gates — the scripts are built and dev-verified, but the
following need the real Pi:

- **P5.1** — official `crispasr` arm64 binary (release train `v0.8.61`, incl.
  #689 — staged since 2026-12-18) runs `--server` with per-request
  hotwords; first on-hardware latency numbers vs the §6.4 ≤ 4 s target (dev
  baseline: p90 0.46 s — `frontend/daemon/reports/latency-baseline-2026-12-17-v9.md`).
- **P5.2** — flutter-pi renders on the tethered 5" panel (800×480 + USB evdev
  touch); finalize the runtime lib list from the installer's apt set; DPR check.
- **P5.8** — radios + GDL 90: see `stratux/README.md` (lsusb IDs, `/dev/uatradio`
  + `/dev/ublox7/8`, `0x00/0x0A/0x14` on UDP :4000, `vcgencmd` undervoltage,
  RF hum, core pinning).

## 8. Building the artifact (dev machine)

```sh
./deploy/package.sh                 # full artifact (downloads crispasr once, caches in deploy/.cache/)
./deploy/package.sh --build-ui      # rebuild the flutter-pi bundle first (do this after UI changes!)
./deploy/package.sh --dry-run       # sanity checks + plan only
```

Output: `dist/atcaption-pi/` + `dist/atcaption-pi-<version>.tar.gz(.sha256)`.
The packager refuses to ship a stale UI bundle silently (warns when `lib/`
sources are newer than `app.so`) and verifies ELF-aarch64 on crispasr/UI
binaries. Inputs: v9 model (`releases/model/`), `config/` data files, daemon
source + B10 shared subset, fixtures, units, `install.sh`.