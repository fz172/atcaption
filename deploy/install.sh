#!/usr/bin/env bash
#
# ATCaption one-command Pi deployment — REQUIREMENTS §12.2, task P5.5.
#
# Run ON the Raspberry Pi (freshly imaged Bookworm 64-bit, or an existing
# install to upgrade in place):
#
#   sudo ./install.sh                      # core install (daemon + UI)
#   sudo ./install.sh --with-stratux       # + internal GPS/ADS-B → GDL 90
#   sudo ./install.sh --uninstall          # remove (keeps logs + settings)
#
# Idempotent: re-running upgrades in place (stop → swap → start → verify) and
# never leaves a half-installed service running (ERR trap stops started units;
# one previous generation is kept at /opt/atcaption/*.old for rollback).
#
# Design + rationale: packaging_plan.md (repo root); operator manual:
# deploy/README.md.
#
# Bash on Debian — portable constructs only.

set -euo pipefail

BUNDLE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PREFIX=/opt/atcaption
STATE=/var/lib/atcaption
RUN_DIR=/run/atcaption
SOCKET="$RUN_DIR/daemon.sock"
SERVICE_USER=atcaption
STRATUX_DEB_URL="https://github.com/stratux/stratux/releases/download/v2.0-pre6/stratux-2.0-pre6-arm64.deb"

WITH_STRATUX=0
TRIM_STRATUX=0
STRATUX_FAN=1
WITH_UI=1
SKIP_APT=0
SKIP_SMOKE=0
UNINSTALL=0
STRATUX_DEB_PATH=""
UNITS_STARTED=0
STEP="startup"

log()  { echo "[install] $*"; }
warn() { echo "[install] WARNING: $*" >&2; }
die()  { echo "[install] FATAL (step: $STEP): $*" >&2; cleanup_on_failure; exit 1; }

cleanup_on_failure() {
  if [[ $UNITS_STARTED -eq 1 ]]; then
    log "stopping services (failed install must not leave half-running units)…"
    systemctl stop atcaption-daemon.service atcaption-ui.service 2>/dev/null || true
  fi
  local old
  for old in "$PREFIX"/*.old; do
    if [[ -e "$old" ]]; then log "rollback available: previous generation at $old"; fi
  done
}
trap 'echo "[install] FATAL (step: $STEP, line $LINENO): unexpected error" >&2; cleanup_on_failure' ERR

# --- args --------------------------------------------------------------------
while [[ $# -gt 0 ]]; do
  case "$1" in
    --bundle)         BUNDLE="$2"; shift 2 ;;
    --with-stratux)   WITH_STRATUX=1; shift ;;
    --trim-stratux)   TRIM_STRATUX=1; WITH_STRATUX=1; shift ;;
    --no-stratux-fan) STRATUX_FAN=0; shift ;;
    --stratux-deb)    STRATUX_DEB_PATH="$2"; shift 2 ;;
    --no-ui)          WITH_UI=0; shift ;;
    --skip-apt)       SKIP_APT=1; shift ;;
    --skip-smoke)     SKIP_SMOKE=1; shift ;;
    --service-user)   SERVICE_USER="$2"; shift 2 ;;
    --uninstall)      UNINSTALL=1; shift ;;
    -h|--help)
      sed -n '2,20p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'
      exit 0 ;;
    *) echo "install.sh: unknown option: $1" >&2; exit 2 ;;
  esac
done

# --- root --------------------------------------------------------------------
if [[ "$(id -u)" -ne 0 ]]; then
  exec sudo -E bash "${BASH_SOURCE[0]}" "$@"
fi

# --- uninstall ----------------------------------------------------------------
if [[ $UNINSTALL -eq 1 ]]; then
  log "uninstalling ATCaption (keeping $STATE — logs + settings — and the $SERVICE_USER user)…"
  systemctl disable --now atcaption-daemon.service atcaption-ui.service 2>/dev/null || true
  rm -f /etc/systemd/system/atcaption-daemon.service /etc/systemd/system/atcaption-ui.service
  rm -rf /etc/systemd/system/stratux.service.d
  systemctl daemon-reload
  rm -rf "$PREFIX"
  log "done. Kept: $STATE (settings.json + logs), user $SERVICE_USER, apt packages."
  log "Stratux is NOT removed by --uninstall; to remove it: sudo dpkg -r stratux && sudo apt-get -f install -y"
  exit 0
fi

# --- guards --------------------------------------------------------------------
STEP="guards"
[[ "$(uname -s)" == "Linux" ]] || die "this script installs on Linux (the Pi); packaging happens on the dev machine via deploy/package.sh"
[[ "$(uname -m)" == "aarch64" ]] || die "expected aarch64 (Pi), got $(uname -m) — the staged crispasr/UI binaries are ARM64"
if [[ -r /etc/os-release ]]; then
  # shellcheck disable=SC1091
  . /etc/os-release
  case "${VERSION_ID:-}" in
    12) : ;;  # Bookworm — the target (§2/§12.4)
    *)  warn "untested OS: ${PRETTY_NAME:-unknown} (target is Raspberry Pi OS Bookworm 64-bit); continuing" ;;
  esac
fi

# --- bundle integrity ----------------------------------------------------------
STEP="bundle-checks"
[[ -f "$BUNDLE/VERSION" ]] || die "not a staging bundle: $BUNDLE/VERSION missing (run deploy/package.sh on the dev machine)"
[[ -f "$BUNDLE/SHA256SUMS" ]] || die "not a staging bundle: $BUNDLE/SHA256SUMS missing"
for f in \
  "$BUNDLE/install.sh" \
  "$BUNDLE/model/model-q8_0.gguf" \
  "$BUNDLE/bin/crispasr" \
  "$BUNDLE/daemon/pyproject.toml" \
  "$BUNDLE/shared/atcaption/normalize.py" \
  "$BUNDLE/config/atc_hotwords.txt" \
  "$BUNDLE/fixtures/atc_smoke.wav" \
  "$BUNDLE/systemd/atcaption-daemon.service" \
  "$BUNDLE/systemd/atcaption-ui.service" \
  "$BUNDLE/systemd/stratux-core3.conf" \
; do
  [[ -e "$f" ]] || die "bundle incomplete: missing $f"
done
if [[ $WITH_UI -eq 1 ]]; then
  for f in "$BUNDLE/ui/flutter-pi" "$BUNDLE/ui/app.so" "$BUNDLE/ui/libflutter_engine.so"; do
    [[ -e "$f" ]] || die "bundle incomplete (UI): missing $f"
  done
fi
log "verifying checksums…"
( cd "$BUNDLE" && sha256sum -c SHA256SUMS --quiet ) || die "checksum verification failed — bundle is corrupt or tampered with; re-copy from the dev machine"
VERSION_STRING="$(python3 -c 'import json; print(json.load(open("'"$BUNDLE"'/VERSION"))["version_string"])')"
log "bundle version: $VERSION_STRING"

# --- stop existing install (upgrade-safe swap) ---------------------------------
STEP="stop-existing"
if systemctl list-unit-files atcaption-daemon.service >/dev/null 2>&1 && systemctl is-enabled atcaption-daemon.service >/dev/null 2>&1; then
  log "stopping existing services for upgrade…"
  systemctl stop atcaption-daemon.service atcaption-ui.service 2>/dev/null || true
fi

# --- OS dependencies -------------------------------------------------------------
STEP="apt"
if [[ $SKIP_APT -eq 0 ]]; then
  log "installing OS dependencies…"
  export DEBIAN_FRONTEND=noninteractive
  apt-get update -q
  # python3-venv: daemon venv; alsa-utils: arecord capture (§5); the rest are the
  # flutter-pi runtime libs (DRM/KMS + EGL/GLES + evdev touch). Final list is
  # confirmed by the P5.2 hardware check.
  apt-get install -y -q --no-install-recommends \
    python3-venv alsa-utils libdrm2 libegl1 libgles2 libgbm1 libevdev2
  if [[ $WITH_STRATUX -eq 1 ]]; then
    apt-get install -y -q --no-install-recommends curl ca-certificates
  fi
else
  log "--skip-apt: assuming OS dependencies are present"
fi

# --- service user + directories ---------------------------------------------------
STEP="user"
if ! id -u "$SERVICE_USER" >/dev/null 2>&1; then
  log "creating system user ${SERVICE_USER}…"
  useradd --system --home "$STATE" --shell /usr/sbin/nologin "$SERVICE_USER"
fi
usermod -aG audio,video,render,input,dialout "$SERVICE_USER"
install -d -m 0755 "$PREFIX" "$STATE/logs"
chown "$SERVICE_USER" "$STATE" "$STATE/logs"

# --- helpers: staged tree swap -----------------------------------------------------
copy_tree() { # SRC DEST — tar pipe, __pycache__ pruned
  mkdir -p "$DEST_TMP"
  (cd "$1" && tar cf - --exclude='__pycache__' .) | (cd "$DEST_TMP" && tar xf -)
}
swap_tree() { # SRC DEST — stage DEST.new, keep one DEST.old generation
  local src="$1" dst="$2"
  rm -rf "$dst.new" "$dst.old"
  DEST_TMP="$dst.new"
  copy_tree "$src"
  DEST_TMP=""
  if [[ -e "$dst" ]]; then mv "$dst" "$dst.old"; fi
  mv "$dst.new" "$dst"
}
sha_of() { sha256sum "$1" | cut -d' ' -f1; }

# --- artifacts ----------------------------------------------------------------------
STEP="artifacts"
log "installing artifacts into ${PREFIX}…"

# Model (504 MB): copy only when missing or changed.
MODEL_SRC="$BUNDLE/model/model-q8_0.gguf"
MODEL_DST="$PREFIX/model/model-q8_0.gguf"
install -d "$PREFIX/model"
if [[ ! -f "$MODEL_DST" ]] || [[ "$(sha_of "$MODEL_SRC")" != "$(sha_of "$MODEL_DST")" ]]; then
  cp "$MODEL_SRC" "$MODEL_DST.tmp" && mv "$MODEL_DST.tmp" "$MODEL_DST"
  log "model installed ($(du -h "$MODEL_DST" | cut -f1))"
else
  log "model unchanged (sha256 match) — skipped copy"
fi
if [[ -f "$BUNDLE/model/train_summary.json" ]]; then
  cp "$BUNDLE/model/train_summary.json" "$PREFIX/model/"
fi
if [[ -f "$BUNDLE/model/README.md" ]]; then
  cp "$BUNDLE/model/README.md" "$PREFIX/model/"
fi

# crispasr binary + notices.
install -d "$PREFIX/bin"
cp "$BUNDLE/bin/crispasr" "$PREFIX/bin/crispasr.tmp" && mv "$PREFIX/bin/crispasr.tmp" "$PREFIX/bin/crispasr"
chmod 0755 "$PREFIX/bin/crispasr"
if [[ -d "$BUNDLE/bin/notices" ]]; then
  cp -R "$BUNDLE/bin/notices" "$PREFIX/bin/"
fi
if [[ -f "$BUNDLE/bin/THIRD_PARTY_NOTICES.txt" ]]; then
  cp "$BUNDLE/bin/THIRD_PARTY_NOTICES.txt" "$PREFIX/bin/"
fi

# Daemon tree (venv preserved across upgrades) + shared subset + config + fixtures.
DAEMON_STAGE="$PREFIX/daemon.new"
rm -rf "$DAEMON_STAGE" "$DAEMON_STAGE/venv"
mkdir -p "$DAEMON_STAGE"
(cd "$BUNDLE/daemon" && tar cf - --exclude='__pycache__' .) | (cd "$DAEMON_STAGE" && tar xf -)
if [[ -d "$PREFIX/daemon/venv" ]]; then
  mv "$PREFIX/daemon/venv" "$DAEMON_STAGE/venv"   # reuse (upgraded below in place)
fi
rm -rf "$PREFIX/daemon.old"
if [[ -d "$PREFIX/daemon" ]]; then
  mv "$PREFIX/daemon" "$PREFIX/daemon.old"
fi
mv "$DAEMON_STAGE" "$PREFIX/daemon"

swap_tree "$BUNDLE/shared" "$PREFIX/shared"
swap_tree "$BUNDLE/config" "$PREFIX/config"
swap_tree "$BUNDLE/fixtures" "$PREFIX/fixtures"
if [[ $WITH_UI -eq 1 ]]; then
  swap_tree "$BUNDLE/ui" "$PREFIX/ui"
fi
cp "$BUNDLE/VERSION" "$PREFIX/VERSION"

# Settings: seed only when absent (never clobber field settings).
if [[ ! -f "$STATE/settings.json" ]]; then
  echo '{}' > "$STATE/settings.json"
  chown "$SERVICE_USER" "$STATE/settings.json"
  log "seeded $STATE/settings.json (defaults)"
fi

# --- venv + package install --------------------------------------------------------
STEP="venv"
VENV="$PREFIX/daemon/venv"
if [[ ! -x "$VENV/bin/python" ]]; then
  log "creating daemon venv…"
  python3 -m venv "$VENV"
fi
# Zero runtime dependencies (§12.4): only the build backend is needed. Preinstall
# hatchling so upgrades can run with --no-build-isolation (offline-friendly).
if ! "$VENV/bin/python" -c "import hatchling" 2>/dev/null; then
  "$VENV/bin/pip" install -q hatchling 2>/dev/null \
    || warn "could not preinstall hatchling (offline?) — falling back to pip build isolation"
fi
PIP_NOISO=""
if "$VENV/bin/python" -c "import hatchling" 2>/dev/null; then
  PIP_NOISO="--no-build-isolation"
fi
log "installing atcaption-daemon into venv…"
# shellcheck disable=SC2086
"$VENV/bin/pip" install -q $PIP_NOISO --force-reinstall --no-deps "$PREFIX/daemon"
chown -R "$SERVICE_USER" "$VENV" 2>/dev/null || true

# --- systemd units --------------------------------------------------------------------
STEP="systemd"
log "installing systemd units…"
install -m 0644 "$BUNDLE/systemd/atcaption-daemon.service" /etc/systemd/system/atcaption-daemon.service
if [[ $WITH_UI -eq 1 ]]; then
  install -m 0644 "$BUNDLE/systemd/atcaption-ui.service" /etc/systemd/system/atcaption-ui.service
fi
if [[ "$SERVICE_USER" != "atcaption" ]]; then
  sed -i "s/^User=atcaption$/User=$SERVICE_USER/" \
    /etc/systemd/system/atcaption-daemon.service /etc/systemd/system/atcaption-ui.service 2>/dev/null || true
fi
systemctl daemon-reload

# --- stratux (optional) ------------------------------------------------------------------
if [[ $WITH_STRATUX -eq 1 ]]; then
  STEP="stratux"
  DEB=""
  if [[ -n "$STRATUX_DEB_PATH" ]]; then
    DEB="$STRATUX_DEB_PATH"
  elif dpkg -s stratux >/dev/null 2>&1; then
    STX_VER="$(dpkg-query -W -f='${Version}' stratux 2>/dev/null || echo '?')"
    log "stratux already installed ($STX_VER) — keeping it (pass --stratux-deb to force a specific build)"
  else
    DEB="/tmp/stratux-2.0-pre6-arm64.deb"
    log "downloading stratux deb…"
    curl -fL --retry 3 -o "$DEB" "$STRATUX_DEB_URL" || die "could not download the stratux deb (use --stratux-deb for an offline copy)"
  fi
  if [[ -n "$DEB" ]]; then
    log "installing stratux deb…"
    apt-get install -y -q "$DEB" || { dpkg -i "$DEB"; apt-get -f install -y -q; }
  fi
  # Pin internal-only config: UAT on, OGN off (merge — preserve field keys).
  python3 - <<'EOF'
import json, os
p = "/boot/firmware/stratux.conf"
d = {}
if os.path.exists(p):
    try:
        d = json.load(open(p))
    except Exception:
        d = {}
d["UAT_Enabled"] = True
d["OGN_Enabled"] = False
with open(p, "w") as f:
    json.dump(d, f, indent=2)
print("[install] pinned /boot/firmware/stratux.conf: UAT_Enabled=true OGN_Enabled=false")
EOF
  # Core-3 isolation drop-in (§12.4 CPU plan).
  install -d /etc/systemd/system/stratux.service.d
  install -m 0644 "$BUNDLE/systemd/stratux-core3.conf" /etc/systemd/system/stratux.service.d/10-atcaption-core3.conf
  systemctl daemon-reload
  if [[ $STRATUX_FAN -eq 0 ]]; then
    systemctl disable --now stratux_fancontrol 2>/dev/null || true
    systemctl mask stratux_fancontrol 2>/dev/null || true
  fi
  if [[ $TRIM_STRATUX -eq 1 ]]; then
    log "trimming stratux UI-only assets (www/mapdata/ogn/softrf)…"
    rm -rf /opt/stratux/www /opt/stratux/mapdata /opt/stratux/ogn /opt/stratux/softrf
  fi
  # stratuxrun owns the u-blox serial; ownship arrives via GDL 90 0x0A. Two
  # owners on one port would conflict → keep the daemon's gps_device null.
  python3 - "$STATE/settings.json" <<'EOF'
import json, sys
p = sys.argv[1]
try:
    d = json.load(open(p))
except Exception:
    d = {}
if d.get("gps_device"):
    d["gps_device"] = None
    with open(p, "w") as f:
        json.dump(d, f, indent=2)
    print("[install] cleared settings.gps_device (stratuxrun owns the GPS serial; ownship via GDL 90 0x0A)")
EOF
  systemctl restart stratux 2>/dev/null || true
fi

# --- kiosk/boot config (idempotent) ------------------------------------------------------
STEP="boot-config"
CMDLINE=/boot/firmware/cmdline.txt
CONFIG_TXT=/boot/firmware/config.txt
if [[ -f "$CMDLINE" ]]; then
  python3 - "$CMDLINE" <<'EOF'
import sys
p = sys.argv[1]
s = open(p).read().strip()
if "consoleblank=0" not in s:
    open(p, "w").write(s + " consoleblank=0")
    print("[install] cmdline.txt: added consoleblank=0 (kiosk screen never blanks)")
EOF
fi
if [[ -f "$CONFIG_TXT" ]] && grep -qi "Raspberry Pi 5" /proc/device-tree/model 2>/dev/null; then
  if ! grep -q "usb_max_current_enable" "$CONFIG_TXT"; then
    echo "usb_max_current_enable=1" >> "$CONFIG_TXT"
    log "config.txt: added usb_max_current_enable=1 (Pi 5 full USB current, §12.4)"
  fi
fi

# --- start services ------------------------------------------------------------------------
STEP="start"
log "enabling + starting services…"
systemctl enable --now atcaption-daemon.service
UNITS_STARTED=1
if [[ $WITH_UI -eq 1 ]]; then
  systemctl enable --now atcaption-ui.service
fi

STEP="wait-socket"
log "waiting for ${SOCKET}…"
OK=0
for _ in $(seq 1 60); do
  if [[ -S "$SOCKET" ]] && systemctl is-active --quiet atcaption-daemon.service; then
    OK=1; break
  fi
  sleep 1
done
if [[ $OK -ne 1 ]]; then
  journalctl -u atcaption-daemon.service --no-pager -n 30 >&2 || true
  die "daemon did not come up (socket missing or service inactive) — see journal above"
fi
log "daemon is up: $SOCKET"

# --- doctor (warn-only; missing USB audio/radios must not brick an install) -----------------
STEP="doctor"
log "running atcaption doctor…"
set +e
"$VENV/bin/atcaption-doctor" \
  --model "$PREFIX/model/model-q8_0.gguf" \
  --crispasr-bin "$PREFIX/bin/crispasr" \
  --config "$STATE/settings.json" \
  --config-dir "$PREFIX/config" \
  --atcaption-src "$PREFIX/shared" \
  --socket "$SOCKET" \
  --version-file "$PREFIX/VERSION" 2>&1 | sed 's/^/[doctor] /'
DOCTOR_RC=${PIPESTATUS[0]}
set -e
if [[ $DOCTOR_RC -ne 0 ]]; then
  warn "doctor reported issues (exit $DOCTOR_RC) — informational on a fresh install (no USB audio/radios attached yet?); review the output above"
fi

# --- smoke test (hard gate, §12.2) -------------------------------------------------------------
if [[ $SKIP_SMOKE -eq 0 ]]; then
  STEP="smoke"
  log "smoke test: fixture WAV through the daemon path…"
  SMOKE_DIR="$(mktemp -d /tmp/atcaption-smoke.XXXXXX)"
  set +e
  "$VENV/bin/atcaption-daemon" \
    --source "file:$BUNDLE/fixtures/atc_smoke.wav" \
    --pacing 0 \
    --socket "$SMOKE_DIR/smoke.sock" \
    --logs-dir "$SMOKE_DIR/logs" \
    --model "$PREFIX/model/model-q8_0.gguf" \
    --crispasr-bin "$PREFIX/bin/crispasr" \
    --config "$SMOKE_DIR/settings.json" \
    --config-dir "$PREFIX/config" \
    --atcaption-src "$PREFIX/shared" \
    --log-level warning > "$SMOKE_DIR/daemon.out" 2>&1 &
  SMOKE_PID=$!
  for _ in $(seq 1 300); do
    kill -0 "$SMOKE_PID" 2>/dev/null || break
    sleep 1
  done
  if kill -0 "$SMOKE_PID" 2>/dev/null; then
    kill "$SMOKE_PID" 2>/dev/null || true
    sleep 2
    kill -9 "$SMOKE_PID" 2>/dev/null || true
  fi
  wait "$SMOKE_PID" 2>/dev/null
  SMOKE_RC=$?
  set -e
  TRANSCRIPTS="$(find "$SMOKE_DIR/logs" -name transcripts.jsonl 2>/dev/null | head -1)"
  EXPECTED="$(python3 -c 'import json; print(json.load(open("'"$BUNDLE"'/fixtures/manifest.json"))["expected_text"])')"
  if [[ -n "$TRANSCRIPTS" ]] && grep -qF "$EXPECTED" "$TRANSCRIPTS"; then
    log "smoke test PASSED: golden transcript matched ($EXPECTED), daemon rc=$SMOKE_RC"
    rm -rf "$SMOKE_DIR"
  else
    echo "----- smoke daemon output (tail) -----" >&2
    tail -30 "$SMOKE_DIR/daemon.out" >&2 || true
    echo "----- smoke transcripts (if any) -----" >&2
    [[ -n "$TRANSCRIPTS" ]] && tail -5 "$TRANSCRIPTS" >&2 || echo "(no transcripts.jsonl)" >&2
    die "smoke test FAILED: expected transcript '$EXPECTED' not produced (logs kept at $SMOKE_DIR). This is the §12.2 gate — fix before flying. (--skip-smoke bypasses, not recommended)"
  fi
fi

# --- summary ------------------------------------------------------------------------------------
STEP="done"
cat <<EOF

[install] ATCaption $VERSION_STRING installed.

  daemon : systemctl status atcaption-daemon   (cores 0-2, Nice=-5)
  UI     : $([[ $WITH_UI -eq 1 ]] && echo "systemctl status atcaption-ui (flutter-pi kiosk)" || echo "skipped (--no-ui)")
  logs   : $STATE/logs (§9 rolling, 512 MB cap)
  config : $STATE/settings.json  ·  data: $PREFIX/config
  doctor : $VENV/bin/atcaption-doctor --model $PREFIX/model/model-q8_0.gguf --crispasr-bin $PREFIX/bin/crispasr --config-dir $PREFIX/config --atcaption-src $PREFIX/shared

Next steps:
  1. Reboot to apply boot-config changes (consoleblank / usb_max_current).
  2. Attach the 5\" HDMI touchscreen — the kiosk should come up at boot (Q16).
  3. First run without GPS/GDL 90: set the Manual Airport Code (Settings → Cockpit).
$([[ $WITH_STRATUX -eq 1 ]] && echo "  4. With radios attached: run the P5.8 checklist in $PREFIX/stratux/README.md." || true)
EOF
log "install complete."