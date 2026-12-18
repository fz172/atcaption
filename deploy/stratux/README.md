# Internal Stratux (`--with-stratux`) — headless GPS + ADS-B → GDL 90

REQUIREMENTS Q15 / §12.2 / task P5.8. This directory documents what
`deploy/install.sh --with-stratux` does and the hardware validation that
remains. **There are no custom udev rules here on purpose** — see
"udev coverage" below.

## Why the Stratux deb at all

Stratux 2.0 is a monolith: GPS ingestion (`main/gps.go`, u-blox NMEA over
serial), 1090ES reception (`stratuxrun` spawns + supervises `bin/dump1090`),
978 UAT decoding (`libdump978.so` via librtlsdr, loaded in-process), and GDL 90
output (UDP `127.0.0.1:4000` + BLE, `main/gen_gdl90.go`) all live inside the
single `stratuxrun` daemon. **No standalone "GPS + ADS-B → GDL 90" package
exists** — the official `stratux-2.0-pre6-arm64.deb` is the only prebuilt arm64
artifact of that engine, and its only dependencies are `libncurses6` +
`librtlsdr0` (both in Bookworm). Verified by unpacking the deb + reading the
source on 2026-12-17.

Everything ATCaption does *not* want is a passenger in the same package, and
each is inert or removable on our headless build:

| Component | Status on our build |
| --- | --- |
| Wi-Fi AP (hostapd/dnsmasq) | **Never activates.** The deb has no hostapd/dnsmasq dependency; AP mode requires manually wiring `post-up /usr/sbin/stratux-wifi.sh` into `/etc/network/interfaces`, which the deb never does and `install.sh` never does. Client Wi-Fi stays untouched. |
| Stratux web UI | In-process `http.FileServer` on the management port — not a separate service. In client mode nothing connects to it: **inert**. Optional: firewall the port, or `--trim-stratux` deletes `www/` + `mapdata/` (~50 MB, UI-only assets). |
| GPIO AHRS | No AHRS hardware in this build (Q15) → emits nothing. |
| OGN (glider tracking) | `OGN_Enabled: false` is the shipped default; pinned off by `install.sh`. |
| AIS (`rtl_ais`) | Only spawns with its own SDR — not present. |
| `stratux_fancontrol` | Enabled by the deb's postinst. **Kept by default** (Pi 5 in a sealed cockpit box runs hot); `install.sh --no-stratux-fan` masks it. |
| mapdata / ogn / softrf firmware zips | Dead weight for the GDL 90 path; `--trim-stratux` removes them. |

## What `install.sh --with-stratux` does (all idempotent)

1. `apt-get install ./stratux-2.0-pre6-arm64.deb` (pinned release; deps resolve
   from apt). The deb's postinst enables + starts `stratux` (and fancontrol).
2. Writes/merges `/boot/firmware/stratux.conf` (plain JSON) pinning
   `{"UAT_Enabled": true, "OGN_Enabled": false}` — other keys set in the field
   are preserved.
3. Installs `stratux.service.d/10-atcaption-core3.conf` (CPUAffinity=3,
   Nice=10 — §12.4 CPU plan).
4. Ensures the ATCaption daemon's `settings.gps_device` stays `null`:
   `stratuxrun` owns the u-blox serial port; ownship position reaches ATCaption
   via GDL 90 message `0x0A`. Two owners on one serial port would conflict.
5. Optional: `--trim-stratux` (remove www/mapdata/ogn/softrf), `--no-stratux-fan`
   (mask fancontrol).

## udev coverage (no custom rules needed)

The deb ships `/etc/udev/rules.d/10-stratux.rules`, which already names the
target hardware:

| Device | USB ID | Symlink |
| --- | --- | --- |
| GPYes GPS (u-blox) | `1546:01a7` (VK-172/GPYes) / `1546:01a8` (GPYes 2.0) | `/dev/ublox7` / `/dev/ublox8` |
| Red Stratux v3 UATRadio (FTDI) | `0403:7028` | `/dev/uatradio` (ftdi_sio auto-loaded) |
| RTL-SDR (1090ES) | `0bda:2838` | handled by librtlsdr; no rule needed (root-run service) |

The deb also ships rules for other radio brands (Pong, uAvionix Ping, SoftRF) —
harmless.

## P5.8 hardware validation checklist (first boot with radios attached)

- [ ] `lsusb` shows: RTL-SDR (`0bda:2838`), UATRadio (`0403:7028`), GPYes GPS
      (`1546:01a7` or `01a8`).
- [ ] `/dev/uatradio`, `/dev/ublox7` (or `ublox8`) exist.
- [ ] `systemctl status stratux` active; `/var/log/stratux.log` progressing.
- [ ] ATCaption sees the feed: `atcaption-doctor` GDL 90 check passes, or the UI
      Settings → Diagnostics shows `gdl90_available: true` with a growing
      traffic count; GDL 90 messages `0x00` (UTC/heartbeat), `0x0A` (ownship),
      `0x14` (traffic) observed on UDP `127.0.0.1:4000`.
- [ ] Zero undervoltage: `vcgencmd get_throttled` → `throttled=0x0` (5 V/5 A PD
      supply + `usb_max_current_enable=1`, §12.4).
- [ ] No SDR RF hum in the audio capture (3.5 mm ground-loop isolator fitted).
- [ ] Cores: `atcaption-daemon` + `crispasr` on 0–2, `stratuxrun`/`dump1090` on
      core 3 (`ps -eLo pid,psr,comm | grep -E 'stratuxrun|dump1090'`).
- [ ] Thermal: `vcgencmd measure_temp` under load, fan spinning (fancontrol).

## Removing Stratux

`install.sh --uninstall` does **not** remove the stratux deb (decision left to
the operator): `sudo dpkg -r stratux && sudo apt-get -f install -y`, then
`sudo rm -rf /etc/systemd/system/stratux.service.d && sudo systemctl daemon-reload`.