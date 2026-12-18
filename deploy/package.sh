#!/usr/bin/env bash
#
# ATCaption Pi staging-artifact builder — REQUIREMENTS §12.1, task P5.4.
#
# One command on the dev machine (macOS or Linux) produces everything the Pi
# needs (§12.1 table): v9 model, official CrispASR linux-arm64 binary, daemon
# source, the B10 shared `atcaption` subset, hotword/airport configs, the
# flutter-pi UI bundle, the smoke fixture, systemd units, stratux templates,
# install.sh, a VERSION manifest and SHA256SUMS — then tars it up.
#
#   ./deploy/package.sh                    # full artifact (downloads crispasr once)
#   ./deploy/package.sh --build-ui         # rebuild the UI bundle first
#   ./deploy/package.sh --dry-run          # sanity checks + plan only
#
# See packaging_plan.md (repo root) for the design and deploy/README.md for
# the bare-SD-card deployment procedure.
#
# Bash 3.2 compatible (macOS /bin/bash): no associative arrays / mapfile.

set -euo pipefail

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

# --- defaults ---------------------------------------------------------------
OUT="$REPO/dist/atcaption-pi"
NO_TAR=0
CRISPRAS_TAG="latest"          # resolved via the GitHub API; pin for reproducibility
CRISPRAS_REPO="CrispStrobe/CrispASR"
CRISPRAS_ASSET="crispasr-linux-arm64.tar.gz"
CRISPRAS_BIN_OVERRIDE=""       # use a local binary instead of downloading
MODEL_OVERRIDE=""
UI_DIR="$REPO/frontend/app/build/flutter-pi/pi5-64"
BUILD_UI=0
SKIP_ARCH=0
DRY_RUN=0

usage() {
  cat <<EOF
ATCaption Pi staging-artifact builder (§12.1 / P5.4)

Usage: ./deploy/package.sh [options]

Options:
  --out DIR             output directory (default: dist/atcaption-pi)
  --no-tar              skip the tarball step
  --crispasr-tag TAG    CrispASR release tag (default: latest via GitHub API)
  --crispasr-bin PATH   use a local crispasr binary (skip download; dev/test)
  --model PATH          model GGUF (default: releases/model/model-q8_0.gguf)
  --ui-dir PATH         flutter-pi bundle dir (default: frontend/app/build/flutter-pi/pi5-64)
  --build-ui            run flutterpi_tool build --arch=arm64 --cpu=pi5 --release first
  --skip-arch-check     don't require ELF aarch64 for crispasr/UI binaries (dev/test)
  --dry-run             sanity checks + plan only, write nothing
  -h, --help            this help
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --out) OUT="$2"; shift 2 ;;
    --no-tar) NO_TAR=1; shift ;;
    --crispasr-tag) CRISPRAS_TAG="$2"; shift 2 ;;
    --crispasr-bin) CRISPRAS_BIN_OVERRIDE="$2"; shift 2 ;;
    --model) MODEL_OVERRIDE="$2"; shift 2 ;;
    --ui-dir) UI_DIR="$2"; shift 2 ;;
    --build-ui) BUILD_UI=1; shift ;;
    --skip-arch-check) SKIP_ARCH=1; shift ;;
    --dry-run) DRY_RUN=1; shift ;;
    -h|--help) usage; exit 0 ;;
    *) echo "package.sh: unknown option: $1" >&2; usage >&2; exit 2 ;;
  esac
done

say()  { echo "[package] $*"; }
die()  { echo "[package] FATAL: $*" >&2; exit 1; }
sha256() {
  if command -v sha256sum >/dev/null 2>&1; then
    sha256sum "$1" | cut -d' ' -f1
  else
    shasum -a 256 "$1" | cut -d' ' -f1
  fi
}
# copy_tree SRC DEST — cp -R with __pycache__/.git pruning (BSD-tar pipe; rsync
# flags differ between macOS releases, tar does not).
copy_tree() {
  local src="$1" dst="$2"
  mkdir -p "$dst"
  (cd "$src" && tar cf - --exclude='__pycache__' --exclude='.git' .) | (cd "$dst" && tar xf -)
}
arch_ok() { # $1 = path; echoes nothing, returns 0 when ELF aarch64
  local f="$1" out
  out="$(file -b "$f" 2>/dev/null || true)"
  case "$out" in
    *ELF*aarch64*|*ELF*ARM*) return 0 ;;
    *) return 1 ;;
  esac
}

# --- 1. sanity checks (read-only; also run under --dry-run) ------------------
MODEL="${MODEL_OVERRIDE:-$REPO/releases/model/model-q8_0.gguf}"
[[ -f "$MODEL" ]] || die "model not found: $MODEL (run the release promotion first; see releases/model/README.md)"
for f in \
  "$REPO/config/atc_hotwords.txt" \
  "$REPO/config/aircraft_airlines_hotwords.txt" \
  "$REPO/config/airport_coords.csv" \
  "$REPO/config/airport_runways.csv" \
  "$REPO/config/airport_frequencies.csv" \
  "$REPO/frontend/fixtures/atc_smoke.wav" \
  "$REPO/frontend/fixtures/manifest.json" \
  "$REPO/frontend/daemon/pyproject.toml" \
  "$REPO/frontend/daemon/src/atcaption_daemon/__main__.py" \
  "$REPO/src/atcaption/normalize.py" \
  "$REPO/src/atcaption/wer.py" \
  "$REPO/src/atcaption/airports.py" \
  "$REPO/src/atcaption/transcribers/degeneration.py" \
  "$REPO/src/atcaption/postprocess/__init__.py" \
  "$REPO/deploy/install.sh" \
  "$REPO/deploy/units/atcaption-daemon.service" \
  "$REPO/deploy/units/atcaption-ui.service" \
  "$REPO/deploy/units/stratux-core3.conf" \
  "$REPO/deploy/stratux/README.md" \
; do
  [[ -e "$f" ]] || die "required input missing: $f"
done

# UI bundle: optional until --build-ui; required otherwise.
if [[ ! -d "$UI_DIR" ]] && [[ $BUILD_UI -eq 1 ]]; then
  : # created by the build below
elif [[ ! -d "$UI_DIR" ]]; then
  die "UI bundle not found: $UI_DIR
Build it first (from frontend/app/, fvm picks the pinned SDK):
  fvm flutter pub get
  fvm flutter pub global activate flutterpi_tool   # once per SDK
  fvm exec bash -c 'PATH=\"\$HOME/.pub-cache/bin:\$PATH\" flutterpi_tool build --arch=arm64 --cpu=pi5 --release'
or pass --build-ui to let package.sh run it."
fi

if [[ $DRY_RUN -eq 1 ]]; then
  say "dry run: all sanity checks passed"
  say "would stage: $OUT (+ tarball in dist/)"
  say "crispasr: ${CRISPRAS_BIN_OVERRIDE:-$CRISPRAS_REPO@$CRISPRAS_TAG ($CRISPRAS_ASSET)}"
  say "model:    $MODEL"
  say "ui:       $UI_DIR"
  exit 0
fi

# --- 2. optional UI rebuild --------------------------------------------------
if [[ $BUILD_UI -eq 1 ]]; then
  say "building UI bundle (flutterpi_tool, arm64/pi5/release)…"
  (
    cd "$REPO/frontend/app"
    command -v fvm >/dev/null || die "fvm not found — install it (https://fvm.app) and pin Flutter 3.47.9"
    fvm flutter pub get
    fvm exec bash -c 'PATH="$HOME/.pub-cache/bin:$PATH" flutterpi_tool build --arch=arm64 --cpu=pi5 --release'
  )
fi
# Staleness warning: app.so older than the newest lib/ source?
if [[ -f "$UI_DIR/app.so" ]]; then
  NEWEST_SRC="$(find "$REPO/frontend/app/lib" -type f -newer "$UI_DIR/app.so" 2>/dev/null | head -1 || true)"
  if [[ -n "$NEWEST_SRC" ]]; then
    say "WARNING: UI bundle looks stale — $NEWEST_SRC is newer than app.so;"
    say "         re-run with --build-ui to pick up the latest UI changes."
  fi
fi

# --- 3. crispasr binary ------------------------------------------------------
CACHE="$REPO/deploy/.cache"
mkdir -p "$OUT"/{bin,model,daemon,shared,config,ui,fixtures,systemd,stratux}

if [[ -n "$CRISPRAS_BIN_OVERRIDE" ]]; then
  [[ -f "$CRISPRAS_BIN_OVERRIDE" ]] || die "crispasr binary not found: $CRISPRAS_BIN_OVERRIDE"
  say "crispasr: using local binary $CRISPRAS_BIN_OVERRIDE"
  cp "$CRISPRAS_BIN_OVERRIDE" "$OUT/bin/crispasr"
  chmod +x "$OUT/bin/crispasr"
  if [[ $SKIP_ARCH -eq 0 ]] && ! arch_ok "$OUT/bin/crispasr"; then
    die "crispasr is not an ELF aarch64 binary: $(file -b "$OUT/bin/crispasr")"
  fi
else
  mkdir -p "$CACHE"
  TAG="$CRISPRAS_TAG"
  if [[ "$TAG" == "latest" ]]; then
    say "resolving latest $CRISPRAS_REPO release…"
    TAG="$(curl -fsSL "https://api.github.com/repos/$CRISPRAS_REPO/releases/latest" \
      | python3 -c 'import json,sys; print(json.load(sys.stdin)["tag_name"])')"
    [[ -n "$TAG" ]] || die "could not resolve the latest release tag"
  fi
  say "crispasr: $CRISPRAS_REPO $TAG ($CRISPRAS_ASSET)"
  TARBALL="$CACHE/$CRISPRAS_ASSET-$TAG"
  if [[ ! -f "$TARBALL" ]]; then
    URL="$(curl -fsSL "https://api.github.com/repos/$CRISPRAS_REPO/releases/tags/$TAG" \
      | python3 -c "
import json,sys
for a in json.load(sys.stdin)['assets']:
    if a['name'] == '$CRISPRAS_ASSET':
        print(a['browser_download_url']); break
else:
    sys.exit('asset not found: $CRISPRAS_ASSET in $TAG')
")"
    curl -fL --retry 3 -o "$TARBALL.part" "$URL"
    mv "$TARBALL.part" "$TARBALL"
  else
    say "crispasr: using cache $TARBALL"
  fi
  # Extract, verify arch, install binary + license notices.
  EXTRACT="$(mktemp -d)"
  tar xzf "$TARBALL" -C "$EXTRACT"
  BIN="$(find "$EXTRACT" -type f -name crispasr | head -1)"
  [[ -n "$BIN" ]] || die "no 'crispasr' binary inside $TARBALL"
  cp "$BIN" "$OUT/bin/crispasr"
  chmod +x "$OUT/bin/crispasr"
  if [[ $SKIP_ARCH -eq 0 ]] && ! arch_ok "$OUT/bin/crispasr"; then
    die "crispasr is not an ELF aarch64 binary: $(file -b "$OUT/bin/crispasr")"
  fi
  # License/notice files shipped alongside the binary.
  mkdir -p "$OUT/bin/notices"
  while IFS= read -r notice; do
    cp "$notice" "$OUT/bin/notices/"
  done < <(find "$EXTRACT" -maxdepth 3 -type f \( -iname 'LICENSE*' -o -iname '*NOTICE*' -o -iname 'COPYING*' -o -iname '*EULA*' \) 2>/dev/null || true)
  rm -rf "$EXTRACT"
fi
{
  echo "CrispASR third-party notices"
  echo "============================"
  echo
  echo "Binary: crispasr ($CRISPRAS_REPO ${CRISPRAS_BIN_OVERRIDE:+local build}${CRISPRAS_BIN_OVERRIDE:-$CRISPRAS_TAG})"
  echo "Upstream: https://github.com/$CRISPRAS_REPO — license terms per the upstream"
  echo "release; any LICENSE/NOTICE/COPYING files shipped in the release archive are"
  echo "copied verbatim under bin/notices/."
  ls -1 "$OUT/bin/notices" 2>/dev/null | sed 's/^/  - /' || true
} > "$OUT/bin/THIRD_PARTY_NOTICES.txt"

# --- 4. daemon + shared subset (B10) ----------------------------------------
say "staging daemon + shared subset…"
copy_tree "$REPO/frontend/daemon/src" "$OUT/daemon/src"
cp "$REPO/frontend/daemon/pyproject.toml" "$OUT/daemon/pyproject.toml"
if [[ -f "$REPO/frontend/daemon/README.md" ]]; then
  cp "$REPO/frontend/daemon/README.md" "$OUT/daemon/README.md"
fi

# B10 file-fallback subset (atcaption_daemon.shared._SHARED_MODULES + the whole
# postprocess plugin package). Pure stdlib — never the root distribution.
mkdir -p "$OUT/shared/atcaption/transcribers"
cp "$REPO/src/atcaption/normalize.py"            "$OUT/shared/atcaption/normalize.py"
cp "$REPO/src/atcaption/wer.py"                  "$OUT/shared/atcaption/wer.py"
cp "$REPO/src/atcaption/airports.py"             "$OUT/shared/atcaption/airports.py"
cp "$REPO/src/atcaption/transcribers/degeneration.py" "$OUT/shared/atcaption/transcribers/degeneration.py"
copy_tree "$REPO/src/atcaption/postprocess"      "$OUT/shared/atcaption/postprocess"

# --- 5. config + model + fixtures -------------------------------------------
say "staging config + model + fixtures…"
for f in atc_hotwords.txt aircraft_airlines_hotwords.txt airport_coords.csv airport_runways.csv airport_frequencies.csv; do
  cp "$REPO/config/$f" "$OUT/config/$f"
done
cp "$MODEL" "$OUT/model/$(basename "$MODEL")"
if [[ -f "$REPO/releases/model/train_summary.json" ]]; then
  cp "$REPO/releases/model/train_summary.json" "$OUT/model/"
fi
if [[ -f "$REPO/releases/model/README.md" ]]; then
  cp "$REPO/releases/model/README.md" "$OUT/model/"
fi
cp "$REPO/frontend/fixtures/atc_smoke.wav" "$REPO/frontend/fixtures/manifest.json" "$OUT/fixtures/"

# --- 6. UI bundle -------------------------------------------------------------
say "staging UI bundle from ${UI_DIR}…"
copy_tree "$UI_DIR" "$OUT/ui"
for f in flutter-pi app.so libflutter_engine.so; do
  [[ -f "$OUT/ui/$f" ]] || die "UI bundle incomplete: missing $f (rebuild with --build-ui)"
done
if [[ $SKIP_ARCH -eq 0 ]]; then
  for f in flutter-pi app.so libflutter_engine.so; do
    arch_ok "$OUT/ui/$f" || die "UI artifact not ELF aarch64: ui/$f ($(file -b "$OUT/ui/$f"))"
  done
fi

# --- 7. systemd units + stratux + install.sh ---------------------------------
cp "$REPO/deploy/units/atcaption-daemon.service" "$REPO/deploy/units/atcaption-ui.service" "$REPO/deploy/units/stratux-core3.conf" "$OUT/systemd/"
cp "$REPO/deploy/stratux/README.md" "$OUT/stratux/"
cp "$REPO/deploy/install.sh" "$OUT/install.sh"
chmod +x "$OUT/install.sh"

# --- 8. VERSION manifest + SHA256SUMS ----------------------------------------
say "writing VERSION manifest…"
python3 "$REPO/deploy/version.py" \
  --out "$OUT/VERSION" \
  --model "$OUT/model/$(basename "$MODEL")" \
  --crispasr "$OUT/bin/crispasr" \
  --checksum "$OUT/ui/app.so" \
  --checksum "$OUT/ui/flutter-pi" \
  --checksum "$OUT/fixtures/atc_smoke.wav" \
  --checksum "$OUT/config/atc_hotwords.txt" \
  --checksum "$OUT/config/airport_coords.csv"

(
  cd "$OUT"
  : > SHA256SUMS
  for f in \
    "model/$(basename "$MODEL")" \
    "bin/crispasr" \
    "ui/app.so" \
    "ui/flutter-pi" \
    "ui/libflutter_engine.so" \
    "fixtures/atc_smoke.wav" \
    "config/atc_hotwords.txt" \
    "config/aircraft_airlines_hotwords.txt" \
    "config/airport_coords.csv" \
    "config/airport_runways.csv" \
    "config/airport_frequencies.csv" \
  ; do
    echo "$(sha256 "$f")  $f" >> SHA256SUMS
  done
)

# --- 9. tarball ---------------------------------------------------------------
VERSION_STRING="$(python3 -c 'import json; print(json.load(open("'"$OUT"'/VERSION"))["version_string"])')"
if [[ $NO_TAR -eq 0 ]]; then
  TAR="$REPO/dist/atcaption-pi-$VERSION_STRING.tar.gz"
  TAR_NAME="$(basename "$TAR")"
  say "tarring dist/${TAR_NAME}…"
  (cd "$REPO/dist" && tar czf "$TAR_NAME" "atcaption-pi")
  (cd "$REPO/dist" && echo "$(sha256 "$TAR_NAME")  $TAR_NAME" > "$TAR_NAME.sha256")
  say "artifact: $TAR"
  say "checksum: $(cat "$REPO/dist/$TAR_NAME.sha256")"
fi

say "done — $OUT"
say "deploy:   scp the tarball to the Pi, then:  sudo ./install.sh"
say "          (or from the dev machine:        ./deploy/push.sh user@host)"