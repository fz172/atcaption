"""P2.5 smoke: ``dev.sh`` full-stack launcher (REQUIREMENTS §11.3).

Scope (decided 2026-12-13): launcher-only. The UI half of the done-when
("UI shows replayed transcripts") lands with the P3.3 IPC client; these
tests cover what the launcher itself owns:

* CLI contract: ``--help``, unknown option, missing WAV (fail-fast, no stack),
* the ``--no-ui`` session end-to-end with the REAL stack: daemon file-replay
  startup, socket publication, the §7.1 contract served on that socket
  (``get_state`` → ``state`` frame), clean exit when the replay source ends.

The real-stack session test is skipped without the model/crispasr binary
(CI), matching the gating in ``test_regress.py``.
"""

from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import socket
import tempfile
import time
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
DEV_SH = REPO_ROOT / "dev.sh"
MODEL = REPO_ROOT / "releases" / "model" / "model-q8_0.gguf"
CRISPASR_BIN = REPO_ROOT / "models" / "crispasr" / "crispasr"
DEFAULT_WAV = REPO_ROOT / "frontend" / "fixtures" / "atc_smoke.wav"

requires_real_stack = pytest.mark.skipif(
    not (MODEL.is_file() and CRISPASR_BIN.is_file()),
    reason="crispasr binary or model not present (CI)",
)


def _run(args: list[str], timeout: int = 60, cwd: Path = REPO_ROOT) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["bash", str(DEV_SH), *args],
        capture_output=True,
        text=True,
        timeout=timeout,
        cwd=str(cwd),
    )


# ---------------------------------------------------------------------------
# CLI contract (no stack needed)
# ---------------------------------------------------------------------------


def test_help_exits_zero():
    r = _run(["--help"])
    assert r.returncode == 0
    assert (
        "--no-ui" in r.stdout
        and "--wav" in r.stdout
        and "--skip-doctor" in r.stdout
        and "--no-audio" in r.stdout
        and "--adsb" in r.stdout
        and "--adsb-start-utc" in r.stdout
        and "--gdl90-addr" in r.stdout
    )


def test_unknown_option_fails_fast():
    r = _run(["--nope"])
    assert r.returncode == 2
    assert "unknown option" in r.stderr


def test_missing_wav_fails_fast_without_stack():
    # fails before any uv/doctor/daemon work — fast and stackless
    r = _run(["--wav", "/nonexistent/nope.wav", "--no-ui", "--skip-doctor"])
    assert r.returncode == 2
    assert "not found" in r.stderr


def test_missing_adsb_and_zero_pacing_fail_fast(tmp_path: Path):
    r_missing = _run(["--adsb", "/nonexistent/adsb.json", "--no-ui", "--skip-doctor"])
    assert r_missing.returncode == 2
    assert "ADS-B trace not found" in r_missing.stderr

    adsb_file = tmp_path / "adsb.json"
    adsb_file.write_text('{"center":{"lat":37.0,"lon":-121.0},"utc_start":"2026-12-14T19:00:00Z","aircraft":[]}')
    r_pace0 = _run(["--adsb", str(adsb_file), "--pacing", "0", "--no-ui", "--skip-doctor"])
    assert r_pace0.returncode == 2
    assert "--adsb requires --pacing > 0" in r_pace0.stderr


def test_missing_flag_value_exits_2():
    for flag in ("--wav", "--pacing", "--adsb", "--adsb-start-utc", "--gdl90-addr", "--socket", "--device"):
        r = _run([flag])
        assert r.returncode == 2
        assert "needs a value" in r.stderr


def test_relative_wav_from_subdirectory(tmp_path: Path):
    # Relative --wav resolves against caller's $PWD, even from outside repo root.
    clip = tmp_path / "local.wav"
    clip.write_bytes(DEFAULT_WAV.read_bytes())
    # Fails at --device/--no-ui only if uv missing; pass --wav + --help or unknown after?
    # Better: verify --wav local.wav with an unknown flag doesn't fail on WAV resolution,
    # and missing local.wav from subdir reports tmp_path/missing.wav.
    r_missing = _run(["--wav", "missing.wav", "--no-ui", "--skip-doctor"], cwd=tmp_path)
    assert r_missing.returncode == 2
    assert str(tmp_path / "missing.wav") in r_missing.stderr


# ---------------------------------------------------------------------------
# real-stack --no-ui session
# ---------------------------------------------------------------------------


def _kill_proc_group(proc: subprocess.Popen | None) -> None:
    if proc is None or proc.poll() is not None:
        return
    try:
        pgid = os.getpgid(proc.pid)
        os.killpg(pgid, signal.SIGKILL)
    except OSError:
        proc.kill()
    proc.wait(timeout=10)


def _make_fake_player(tmp_dir: Path) -> tuple[Path, Path, Path]:
    """Create a silent fake audio player script that logs PID + WAV path until killed."""
    player = tmp_dir / "fake_player.sh"
    pid_file = tmp_dir / "player.pid"
    log_file = tmp_dir / "player.log"
    player.write_text(
        "#!/usr/bin/env bash\n"
        "trap 'exit 0' TERM INT\n"
        f'echo "$$" > "{pid_file}"\n'
        f'printf "%s\\n" "$1" >> "{log_file}"\n'
        "sleep 60 &\n"
        "wait $!\n",
        encoding="utf-8",
    )
    player.chmod(0o755)
    return player, pid_file, log_file


@requires_real_stack
def test_no_ui_session_serves_contract():
    """dev.sh --no-ui: doctor preflight + replay + transcript.final + clean exit."""
    assert DEFAULT_WAV.is_file()
    sock_dir = Path(tempfile.mkdtemp(prefix="atc-devsh-", dir="/tmp"))  # AF_UNIX length cap
    sock = sock_dir / "daemon.sock"
    player, pid_file, log_file = _make_fake_player(sock_dir)
    proc: subprocess.Popen[str] | None = None
    try:
        proc = subprocess.Popen(
            [
                "bash",
                str(DEV_SH),
                "--no-ui",
                "--pacing",
                "1.0",
                "--socket",
                sock.name,
                "--wav",
                str(DEFAULT_WAV),
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            cwd=str(sock_dir),
            env={**os.environ, "ATCAPTION_DEV_PLAYER": str(player)},
            start_new_session=True,
        )
        assert proc.stdout is not None

        # 1) the socket must come up (covers doctor --quick + model load + server start)
        deadline = time.monotonic() + 120
        while not sock.exists():
            assert proc.poll() is None, f"daemon died before the socket:\n{proc.stdout.read()}"
            assert time.monotonic() < deadline, "timed out waiting for the socket"
            time.sleep(0.1)

        # 2) the contract is served: get_state → state frame, and transcript.final arrives
        state, final_text = _read_state_and_final(sock, timeout=30)
        assert state["rx"] in {"listening", "transcribing", "paused", "error"}
        assert "15,000" in final_text

        # 3) the session ends cleanly when the replay source ends
        try:
            out, _ = proc.communicate(timeout=90)
        except subprocess.TimeoutExpired:  # pragma: no cover — failure path only
            _kill_proc_group(proc)
            out, _ = proc.communicate()
            pytest.fail(f"daemon did not exit after the replay:\n{out}")
        assert proc.returncode == 0
        assert "preflight: atcaption doctor --quick" in out
        assert "daemon ready" in out
        assert "replay complete" in out
        # Real-time replay started audio playback and cleanup stopped the player.
        assert log_file.is_file()
        assert str(DEFAULT_WAV) in log_file.read_text(encoding="utf-8")
        player_pid = int(pid_file.read_text(encoding="utf-8").strip())
        with pytest.raises(ProcessLookupError):
            os.kill(player_pid, 0)
        # the daemon's own log carries the ready line + clean stop
        log = (sock_dir / "daemon.log").read_text()
        assert "atcaption-daemon ready" in log
        assert "stopped" in log
    finally:
        _kill_proc_group(proc)
        shutil.rmtree(sock_dir, ignore_errors=True)


@requires_real_stack
def test_no_ui_stay_alive_holds_socket_until_sigterm():
    """dev.sh --stay-alive keeps the socket open after replay and cleans up on SIGTERM."""
    sock_dir = Path(tempfile.mkdtemp(prefix="atc-stay-", dir="/tmp"))
    sock = sock_dir / "daemon.sock"
    player, _, log_file = _make_fake_player(sock_dir)
    proc: subprocess.Popen[str] | None = None
    try:
        proc = subprocess.Popen(
            [
                "bash",
                str(DEV_SH),
                "--no-ui",
                "--skip-doctor",
                "--stay-alive",
                "--pacing",
                "0",
                "--socket",
                str(sock),
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            cwd=str(REPO_ROOT),
            env={**os.environ, "ATCAPTION_DEV_PLAYER": str(player)},
            start_new_session=True,
        )
        deadline = time.monotonic() + 120
        while not sock.exists():
            assert proc.poll() is None
            assert time.monotonic() < deadline
            time.sleep(0.1)

        _, final_text = _read_state_and_final(sock, timeout=30)
        assert "15,000" in final_text
        # After replay finished, daemon stays alive and get_state still has the message.
        time.sleep(0.3)
        assert proc.poll() is None
        state, _ = _read_state_and_final(sock, timeout=5, wait_for_final=False)
        assert len(state["messages"]) == 1
        # Non-real-time pacing (--pacing 0) must not launch local audio playback.
        assert not log_file.exists()

        proc.terminate()
        proc.communicate(timeout=20)
        assert not sock.exists()
    finally:
        _kill_proc_group(proc)
        shutil.rmtree(sock_dir, ignore_errors=True)


@requires_real_stack
def test_no_audio_flag_mutes_realtime_replay():
    """dev.sh --no-audio suppresses local playback even at 1.0 real-time pacing."""
    sock_dir = Path(tempfile.mkdtemp(prefix="atc-mute-", dir="/tmp"))
    sock = sock_dir / "daemon.sock"
    player, _, log_file = _make_fake_player(sock_dir)
    proc: subprocess.Popen[str] | None = None
    try:
        proc = subprocess.Popen(
            [
                "bash",
                str(DEV_SH),
                "--no-ui",
                "--skip-doctor",
                "--pacing",
                "1.0",
                "--no-audio",
                "--socket",
                str(sock),
                "--wav",
                str(DEFAULT_WAV),
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            cwd=str(REPO_ROOT),
            env={**os.environ, "ATCAPTION_DEV_PLAYER": str(player)},
            start_new_session=True,
        )
        out, _ = proc.communicate(timeout=90)
        assert proc.returncode == 0, out
        assert not log_file.exists()
    finally:
        _kill_proc_group(proc)
        shutil.rmtree(sock_dir, ignore_errors=True)


def _read_state_and_final(
    sock: Path, timeout: float, *, wait_for_final: bool = True
) -> tuple[dict, str]:
    """Connect, send get_state, and wait for ``state`` (and optionally ``transcript.final``)."""
    deadline = time.monotonic() + timeout
    last_err: Exception | None = None
    while time.monotonic() < deadline:
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
                s.settimeout(2.0)
                s.connect(str(sock))
                s.sendall(json.dumps({"v": 1, "type": "get_state"}).encode() + b"\n")
                buf = b""
                state_frame: dict | None = None
                while time.monotonic() < deadline:
                    try:
                        chunk = s.recv(65536)
                    except socket.timeout:
                        continue
                    if not chunk:
                        break
                    buf += chunk
                    while b"\n" in buf:
                        line, buf = buf.split(b"\n", 1)
                        frame = json.loads(line.decode())
                        if frame.get("v") != 1:
                            continue
                        if frame.get("type") == "state":
                            state_frame = frame
                            if not wait_for_final:
                                return state_frame, ""
                            if frame.get("messages"):
                                return state_frame, frame["messages"][-1]["text"]
                        elif frame.get("type") == "transcript.final" and state_frame is not None:
                            return state_frame, frame["text"]
                last_err = AssertionError("connection closed before expected frames arrived")
        except (ConnectionRefusedError, OSError) as exc:
            last_err = exc
            time.sleep(0.1)
    raise AssertionError(f"no state/final within {timeout}s: {last_err}")