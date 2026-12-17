#!/usr/bin/env bash
#
# ATCaption full-stack dev launcher — REQUIREMENTS §11.3 (task P2.5).
#
#   ./dev.sh                 daemon (file replay, 1× pace) + Flutter UI (macOS)
#   ./dev.sh --no-ui         daemon only — headless pipeline iteration
#
# One session, sane defaults, clean shutdown: the daemon replays the shortest
# committed ATC asset (3.7 s total / 2.6 s gated, WER 0.0 — "42, climb and
# maintain 15,000.") at real-time pace, plays it locally when pacing is 1×,
# and serves the §7.1 IPC contract on a per-user dev socket; the Flutter UI is
# pointed at that socket via --dart-define=ATCAPTION_SOCKET=<path>. Ctrl-C or
# quitting the UI stops both.
#
# Preflight runs `atcaption doctor --quick` (P2.4) so a broken environment
# fails here with an actionable report instead of mid-replay; --skip-doctor
# bypasses it. Prereqs: uv (Python envs), fvm + Flutter 3.47.9 (UI half).

set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ORIG_PWD="$PWD"

# Sane default replay material: staged smoke fixture (frontend/fixtures),
# deterministic golden decode — a fresh checkout needs nothing else.
DEFAULT_WAV="frontend/fixtures/atc_smoke.wav"

usage() {
  cat <<EOF
atcaption dev launcher (REQUIREMENTS §11.3 / P2.5)

Starts the daemon in file-replay mode and the Flutter UI on macOS as one
session; both shut down together (Ctrl-C, or quit the UI).

Usage: ./dev.sh [options]

Options:
  --wav <path>             WAV to replay (default: frontend/fixtures/atc_smoke.wav, 3.7 s / 2.6 s gated)
  --pacing <x>             replay pace: 1.0 = real time (default), 0 = as fast as possible
  --adsb <path>            ADS-B JSON trace to replay as paced GDL 90 UDP packets (requires --pacing > 0)
  --adsb-start-utc <iso>   UTC timestamp matching t=0 of WAV playback (default: JSON utc_start)
  --gdl90-addr <host:port> GDL 90 UDP listen/target address (default: 127.0.0.1:4000)
  --socket <path>          IPC socket (default: \$TMPDIR/atcaption-dev/daemon.sock)
  --device <id>            flutter device id (default: macos)
  --stay-alive             keep the daemon and socket open after replay finishes (auto-enabled with UI)
  --loop                   repeat WAV replay continuously until stopped
  --no-audio               mute local audio playback during real-time replay
  --no-ui                  daemon only — headless pipeline iteration/verification
  --skip-doctor            skip the 'atcaption doctor --quick' preflight
  -h, --help               show this help

Local audio plays automatically when pacing is real-time (1.0) unless --no-audio
is passed. The UI receives the socket path via --dart-define=ATCAPTION_SOCKET=<path>.
Daemon output goes to <socket-dir>/daemon.log (the UI owns this terminal so
hot reload works).
EOF
}

WAV="$DEFAULT_WAV"
WAV_IS_DEFAULT=1
PACING="1.0"
ADSB=""
ADSB_START_UTC=""
GDL90_ADDR="127.0.0.1:4000"
DEVICE="macos"
WITH_UI=1
STAY_ALIVE=0
LOOP=0
PLAY_AUDIO=1
SKIP_DOCTOR=0
SOCKET=""

need_val() {
  if [[ $1 -lt 2 || -z "${2:-}" ]]; then
    echo "dev.sh: $3 needs a value" >&2
    exit 2
  fi
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --wav)            need_val $# "${2:-}" "$1"; WAV="$2"; WAV_IS_DEFAULT=0; shift 2 ;;
    --pacing)         need_val $# "${2:-}" "$1"; PACING="$2"; shift 2 ;;
    --adsb)           need_val $# "${2:-}" "$1"; ADSB="$2"; shift 2 ;;
    --adsb-start-utc) need_val $# "${2:-}" "$1"; ADSB_START_UTC="$2"; shift 2 ;;
    --gdl90-addr)     need_val $# "${2:-}" "$1"; GDL90_ADDR="$2"; shift 2 ;;
    --socket)         need_val $# "${2:-}" "$1"; SOCKET="$2"; shift 2 ;;
    --device)         need_val $# "${2:-}" "$1"; DEVICE="$2"; shift 2 ;;
    --stay-alive)     STAY_ALIVE=1; shift ;;
    --loop)           LOOP=1; shift ;;
    --no-audio)       PLAY_AUDIO=0; shift ;;
    --no-ui)          WITH_UI=0; shift ;;
    --skip-doctor)    SKIP_DOCTOR=1; shift ;;
    -h|--help)        usage; exit 0 ;;
    *)                echo "dev.sh: unknown option '$1' (see --help)" >&2; exit 2 ;;
  esac
done

# --- paths ---------------------------------------------------------------------
TMPD="${TMPDIR:-/tmp}"; TMPD="${TMPD%/}"
[[ -n "$SOCKET" ]] || SOCKET="$TMPD/atcaption-dev/daemon.sock"
[[ "$SOCKET" = /* ]] || SOCKET="$ORIG_PWD/$SOCKET"
SOCKET_DIR="$(dirname "$SOCKET")"
DAEMON_LOG="$SOCKET_DIR/daemon.log"

if [[ "$WAV_IS_DEFAULT" == 1 || "$WAV" = /* ]]; then
  if [[ "$WAV" = /* ]]; then
    WAV_PATH="$WAV"
  else
    WAV_PATH="$REPO_ROOT/$WAV"
  fi
elif [[ -f "$ORIG_PWD/$WAV" ]]; then
  WAV_PATH="$ORIG_PWD/$WAV"
elif [[ -f "$REPO_ROOT/$WAV" ]]; then
  WAV_PATH="$REPO_ROOT/$WAV"
else
  WAV_PATH="$ORIG_PWD/$WAV"
fi
if [[ ! -f "$WAV_PATH" ]]; then
  echo "dev.sh: WAV not found: $WAV_PATH" >&2
  exit 2
fi

ADSB_PATH=""
if [[ -n "$ADSB" ]]; then
  if [[ "$ADSB" = /* ]]; then
    ADSB_PATH="$ADSB"
  elif [[ -f "$ORIG_PWD/$ADSB" ]]; then
    ADSB_PATH="$ORIG_PWD/$ADSB"
  elif [[ -f "$REPO_ROOT/$ADSB" ]]; then
    ADSB_PATH="$REPO_ROOT/$ADSB"
  else
    ADSB_PATH="$ORIG_PWD/$ADSB"
  fi
  if [[ ! -f "$ADSB_PATH" ]]; then
    echo "dev.sh: ADS-B trace not found: $ADSB_PATH" >&2
    exit 2
  fi
  if awk -v p="$PACING" 'BEGIN { exit !(p !~ /^[0-9]+(\.[0-9]+)?$/ || (p + 0) <= 0) }'; then
    echo "dev.sh: --adsb requires --pacing > 0 (got --pacing '$PACING')" >&2
    exit 2
  fi
fi

# --- preflight -------------------------------------------------------------------
if ! command -v uv >/dev/null 2>&1; then
  echo "dev.sh: 'uv' not on PATH — install it first (https://docs.astral.sh/uv/)" >&2
  exit 1
fi
if [[ "$WITH_UI" == 1 ]] && ! command -v fvm >/dev/null 2>&1; then
  echo "dev.sh: 'fvm' not on PATH — install it (e.g. 'brew install fvm'), or run --no-ui" >&2
  exit 1
fi

if [[ "$SKIP_DOCTOR" == 0 ]]; then
  echo "==> preflight: atcaption doctor --quick"
  if ! uv run --project "$REPO_ROOT/frontend/daemon" atcaption-doctor --quick --socket "$SOCKET"; then
    echo "dev.sh: doctor reports failures — fix them above (or pass --skip-doctor to bypass)" >&2
    exit 1
  fi
fi

# --- daemon (background; its output goes to the log, the terminal stays for the UI) ---
mkdir -p "$SOCKET_DIR"
rm -f "$DAEMON_LOG"

DAEMON_ARGS=(--source "file:$WAV_PATH" --pacing "$PACING" --socket "$SOCKET" --logs-dir "$SOCKET_DIR/logs")
if [[ -n "$ADSB_PATH" ]]; then
  SCALED_TTL="$(awk -v p="$PACING" 'BEGIN { v = 180.0 / p; if (v < 5.0) v = 5.0; printf "%.2f", v }')"
  SCALED_STALE="$(awk -v p="$PACING" 'BEGIN { v = 10.0 / p; if (v < 5.0) v = 5.0; printf "%.2f", v }')"
  DAEMON_ARGS+=(--gdl90-addr "$GDL90_ADDR" --gdl90-traffic-ttl "$SCALED_TTL" --gdl90-stale-sec "$SCALED_STALE")
fi
if [[ "$LOOP" == 1 ]]; then
  DAEMON_ARGS+=(--loop)
elif [[ "$WITH_UI" == 1 || "$STAY_ALIVE" == 1 ]]; then
  DAEMON_ARGS+=(--stay-alive)
fi

OWNED_SOCKET=0
AUDIO_PID=""
ADSB_PID=""
ADSB_LOG="$SOCKET_DIR/adsb_replay.log"

is_realtime_pacing() {
  awk -v p="$1" 'BEGIN { exit !(p ~ /^[0-9]+(\.[0-9]+)?$/ && (p + 0) == 1) }'
}

start_audio_playback() {
  [[ "$PLAY_AUDIO" == 1 ]] || return 0
  is_realtime_pacing "$PACING" || return 0

  local -a PLAYER_CMD
  if [[ -n "${ATCAPTION_DEV_PLAYER:-}" ]]; then
    PLAYER_CMD=("$ATCAPTION_DEV_PLAYER")
  elif command -v afplay >/dev/null 2>&1; then
    PLAYER_CMD=(afplay)
  elif command -v paplay >/dev/null 2>&1; then
    PLAYER_CMD=(paplay)
  elif command -v aplay >/dev/null 2>&1; then
    PLAYER_CMD=(aplay -q)
  elif command -v ffplay >/dev/null 2>&1; then
    PLAYER_CMD=(ffplay -nodisp -autoexit -loglevel quiet)
  else
    echo "==> audio: no local player found (afplay/paplay/aplay/ffplay); continuing muted"
    return 0
  fi

  local loop_note=""
  [[ "$LOOP" == 1 ]] && loop_note=" (loop)"
  echo "==> audio: playing '$WAV_PATH' via ${PLAYER_CMD[0]}${loop_note}"

  set -m
  if [[ "$LOOP" == 1 ]]; then
    (
      child_pid=""
      trap '[[ -n "$child_pid" ]] && kill "$child_pid" 2>/dev/null || true; exit 0' TERM INT
      while true; do
        "${PLAYER_CMD[@]}" "$WAV_PATH" </dev/null >/dev/null 2>&1 &
        child_pid=$!
        wait "$child_pid" || true
        child_pid=""
        sleep 1.5 &
        child_pid=$!
        wait "$child_pid" || true
        child_pid=""
      done
    ) </dev/null >/dev/null 2>&1 &
    AUDIO_PID=$!
  else
    "${PLAYER_CMD[@]}" "$WAV_PATH" </dev/null >/dev/null 2>&1 &
    AUDIO_PID=$!
  fi
  set +m
}

stop_audio_playback() {
  if [[ -n "${AUDIO_PID:-}" ]] && kill -0 "$AUDIO_PID" 2>/dev/null; then
    echo "==> stopping audio playback (pid $AUDIO_PID)"
    kill -TERM -- "-$AUDIO_PID" 2>/dev/null || kill -TERM "$AUDIO_PID" 2>/dev/null || true
    local i=0
    while kill -0 "$AUDIO_PID" 2>/dev/null && [[ $i -lt 10 ]]; do
      sleep 0.1
      i=$((i + 1))
    done
    kill -KILL -- "-$AUDIO_PID" 2>/dev/null || kill -KILL "$AUDIO_PID" 2>/dev/null || true
    wait "$AUDIO_PID" 2>/dev/null || true
  fi
  AUDIO_PID=""
}

start_adsb_replay() {
  [[ -n "${ADSB_PATH:-}" ]] || return 0
  rm -f "$ADSB_LOG"
  local -a REPLAY_ARGS=(
    --adsb "$ADSB_PATH"
    --addr "$GDL90_ADDR"
    --pacing "$PACING"
  )
  if [[ -n "$ADSB_START_UTC" ]]; then
    REPLAY_ARGS+=(--start-utc "$ADSB_START_UTC")
  fi
  if [[ "$LOOP" == 1 ]]; then
    REPLAY_ARGS+=(--loop)
  fi
  echo "==> ads-b: replaying '$ADSB_PATH' at pacing ${PACING}x → udp://$GDL90_ADDR"
  set -m
  uv run --project "$REPO_ROOT/frontend/daemon" python "$REPO_ROOT/frontend/tools/replay_gdl90.py" "${REPLAY_ARGS[@]}" \
    >>"$ADSB_LOG" 2>&1 &
  ADSB_PID=$!
  set +m
}

stop_adsb_replay() {
  if [[ -n "${ADSB_PID:-}" ]] && kill -0 "$ADSB_PID" 2>/dev/null; then
    echo "==> stopping ADS-B replay (pid $ADSB_PID)"
    kill -TERM -- "-$ADSB_PID" 2>/dev/null || kill -TERM "$ADSB_PID" 2>/dev/null || true
    local i=0
    while kill -0 "$ADSB_PID" 2>/dev/null && [[ $i -lt 10 ]]; do
      sleep 0.1
      i=$((i + 1))
    done
    kill -KILL -- "-$ADSB_PID" 2>/dev/null || kill -KILL "$ADSB_PID" 2>/dev/null || true
    wait "$ADSB_PID" 2>/dev/null || true
  fi
  ADSB_PID=""
}

echo "==> daemon: replay '$WAV_PATH' at pacing ${PACING}x → socket $SOCKET"
echo "    daemon log: $DAEMON_LOG"
set -m
uv run --project "$REPO_ROOT/frontend/daemon" atcaption-daemon "${DAEMON_ARGS[@]}" \
  >>"$DAEMON_LOG" 2>&1 &
DAEMON_PID=$!
set +m

cleanup() {
  rc=$?
  trap - EXIT INT TERM
  stop_audio_playback
  stop_adsb_replay
  if [[ -n "${DAEMON_PID:-}" ]] && kill -0 "$DAEMON_PID" 2>/dev/null; then
    echo "==> stopping daemon (pid $DAEMON_PID)"
    kill -TERM -- "-$DAEMON_PID" 2>/dev/null || kill -TERM "$DAEMON_PID" 2>/dev/null || true
    i=0
    while kill -0 "$DAEMON_PID" 2>/dev/null && [[ $i -lt 20 ]]; do
      sleep 0.5
      i=$((i + 1))
    done
    kill -KILL -- "-$DAEMON_PID" 2>/dev/null || kill -KILL "$DAEMON_PID" 2>/dev/null || true
  fi
  if [[ "${OWNED_SOCKET:-0}" == 1 ]]; then
    rm -f "$SOCKET"
  fi
  exit "$rc"
}
trap cleanup EXIT INT TERM

# Wait for the IPC socket (covers model load + crispasr server start).
echo "==> waiting for the daemon socket (model load + server start)…"
deadline=$((SECONDS + 120))
while [[ ! -S "$SOCKET" ]]; do
  if ! kill -0 "$DAEMON_PID" 2>/dev/null; then
    echo "dev.sh: daemon exited before the socket came up — log tail:" >&2
    tail -n 20 "$DAEMON_LOG" >&2
    exit 1
  fi
  if ((SECONDS > deadline)); then
    echo "dev.sh: timed out after 120 s waiting for $SOCKET — log tail:" >&2
    tail -n 20 "$DAEMON_LOG" >&2
    exit 1
  fi
  sleep 0.05
done
OWNED_SOCKET=1
echo "==> daemon ready: $SOCKET"
start_audio_playback
start_adsb_replay

# --- UI (foreground: hot reload needs the TTY) --------------------------------------
if [[ "$WITH_UI" == 0 ]]; then
  echo "==> --no-ui: daemon-only session (Ctrl-C to stop; attach a client to $SOCKET)"
  rc=0
  wait "$DAEMON_PID" || rc=$?
  if [[ "$rc" == 0 ]]; then
    echo "==> replay complete — daemon exited cleanly."
  else
    echo "dev.sh: daemon exited with code $rc — log tail:" >&2
    tail -n 20 "$DAEMON_LOG" >&2
  fi
  exit "$rc"
fi

echo "==> UI: fvm flutter run -d $DEVICE (socket via --dart-define=ATCAPTION_SOCKET)"
cd "$REPO_ROOT/frontend/app"
rc=0
fvm flutter run -d "$DEVICE" --dart-define="ATCAPTION_SOCKET=$SOCKET" || rc=$?
exit "$rc"