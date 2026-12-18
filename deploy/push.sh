#!/usr/bin/env bash
#
# ATCaption field-update flow — REQUIREMENTS §12.3, task P5.7.
#
# One command from the dev machine: build the staging artifact → copy it to the
# Pi over regular client Wi-Fi → run install.sh there → show the doctor tail.
#
#   ./deploy/push.sh                          # pi@atcaption.local, core install
#   ./deploy/push.sh pilot@n79uf.local        # explicit host
#   ./deploy/push.sh pilot@n79uf.local --with-stratux --trim-stratux
#
# Flags after the host are passed through to install.sh on the Pi. Run from an
# interactive terminal so the sudo password prompt on the Pi works (ssh
# allocates a tty by default). Overwrites app/model/units cleanly without
# touching OS-level Stratux packages unless --with-stratux is passed.

set -euo pipefail

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
HOST="pi@atcaption.local"
INSTALL_FLAGS=()

for arg in "$@"; do
  case "$arg" in
    -h|--help)
      sed -n '2,20p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'
      exit 0 ;;
    -*) INSTALL_FLAGS+=("$arg") ;;
    *)
      if [[ ${#INSTALL_FLAGS[@]} -gt 0 ]]; then
        echo "push.sh: host must come before flags" >&2; exit 2
      fi
      HOST="$arg" ;;
  esac
done

# --- 1. build the artifact ----------------------------------------------------
"$REPO/deploy/package.sh"

TARBALL="$(ls -t "$REPO"/dist/atcaption-pi-*.tar.gz 2>/dev/null | head -1 || true)"
[[ -n "$TARBALL" ]] || { echo "push.sh: no tarball found in dist/" >&2; exit 1; }
TAR="$TARBALL"
TAR_NAME="$(basename "$TAR")"
EXPECTED_SHA=""
if [[ -f "${TAR}.sha256" ]]; then
  EXPECTED_SHA="$(cut -d' ' -f1 "${TAR}.sha256")"
fi

# --- 2. copy to the Pi ----------------------------------------------------------
echo "[push] copying $TAR_NAME → $HOST:/tmp/ …"
scp -q "$TAR" "$HOST:/tmp/$TAR_NAME"
if [[ -f "${TAR}.sha256" ]]; then
  echo "[push] verifying transfer checksum…"
  ssh -q "$HOST" "cd /tmp && echo '$EXPECTED_SHA  $TAR_NAME' | sha256sum -c --quiet" \
    || { echo "[push] FATAL: transfer checksum mismatch" >&2; exit 1; }
fi

# --- 3. install on the Pi ---------------------------------------------------------
FLAGS_STR=""
for f in "${INSTALL_FLAGS[@]+"${INSTALL_FLAGS[@]}"}"; do
  FLAGS_STR="$FLAGS_STR '$f'"
done
echo "[push] running install.sh on $HOST (flags:${FLAGS_STR:- none})…"
ssh -t "$HOST" bash -s <<EOF || exit 1
set -e
rm -rf ~/atcaption-push
mkdir -p ~/atcaption-push
tar xzf /tmp/$TAR_NAME -C ~/atcaption-push --strip-components=1
cd ~/atcaption-push
sudo ./install.sh$FLAGS_STR
EOF

echo "[push] done — update complete. Check: ssh $HOST 'systemctl status atcaption-daemon atcaption-ui'"