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
import socket
import subprocess
import tempfile
import time
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
DEV_SH = REPO_ROOT / "dev.sh"
MODEL = REPO_ROOT / "releases" / "model" / "model-q8_0.gguf"
CRISPASR_BIN = REPO_ROOT / "models" / "crispasr" / "crispasr"
DEFAULT_WAV = (
    REPO_ROOT
    / "frontend"
    / "daemon"
    / "tests"
    / "assets"
    / "atc"
    / "12_Citation_Bravo_landing_St_Louis_10_25_0019.wav"
)

requires_real_stack = pytest.mark.skipif(
    not (MODEL.is_file() and CRISPASR_BIN.is_file()),
    reason="crispasr binary or model not present (CI)",
)


def _run(args: list[str], timeout: int = 60) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["bash", str(DEV_SH), *args],
        capture_output=True,
        text=True,
        timeout=timeout,
        cwd=str(REPO_ROOT),
    )


# ---------------------------------------------------------------------------
# CLI contract (no stack needed)
# ---------------------------------------------------------------------------


def test_help_exits_zero():
    r = _run(["--help"])
    assert r.returncode == 0
    assert "--no-ui" in r.stdout and "--wav" in r.stdout and "--skip-doctor" in r.stdout


def test_unknown_option_fails_fast():
    r = _run(["--nope"])
    assert r.returncode == 2
    assert "unknown option" in r.stderr


def test_missing_wav_fails_fast_without_stack():
    # fails before any uv/doctor/daemon work — fast and stackless
    r = _run(["--wav", "/nonexistent/nope.wav", "--no-ui", "--skip-doctor"])
    assert r.returncode == 2
    assert "not found" in r.stderr


# ---------------------------------------------------------------------------
# real-stack --no-ui session
# ---------------------------------------------------------------------------


@requires_real_stack
def test_no_ui_session_serves_contract():
    """dev.sh --no-ui: daemon replays the default asset and serves §7.1."""
    assert DEFAULT_WAV.is_file()
    sock_dir = Path(tempfile.mkdtemp(prefix="atc-devsh-", dir="/tmp"))  # AF_UNIX length cap
    sock = sock_dir / "daemon.sock"
    try:
        proc = subprocess.Popen(
            [
                "bash",
                str(DEV_SH),
                "--no-ui",
                "--skip-doctor",
                "--pacing",
                "1.0",
                "--socket",
                str(sock),
                "--wav",
                str(DEFAULT_WAV),
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            cwd=str(REPO_ROOT),
        )
        assert proc.stdout is not None

        # 1) the socket must come up (model load + server start can take a while)
        deadline = time.monotonic() + 120
        while not sock.exists():
            assert proc.poll() is None, f"daemon died before the socket:\n{proc.stdout.read()}"
            assert time.monotonic() < deadline, "timed out waiting for the socket"
            time.sleep(0.1)

        # 2) the contract is served: get_state → a valid state frame
        state = _read_state_frame(sock, timeout=15)
        assert state["rx"] in {"listening", "transcribing", "paused", "error"}

        # 3) the session ends cleanly when the replay source ends
        try:
            out, _ = proc.communicate(timeout=90)
        except subprocess.TimeoutExpired:  # pragma: no cover — failure path only
            proc.kill()
            out, _ = proc.communicate()
            pytest.fail(f"daemon did not exit after the replay:\n{out}")
        assert proc.returncode == 0
        assert "daemon ready" in out
        assert "replay complete" in out
        # the daemon's own log carries the ready line + clean stop
        log = (sock_dir / "daemon.log").read_text()
        assert "atcaption-daemon ready" in log
        assert "stopped" in log
    finally:
        if proc.poll() is None:  # pragma: no cover — failure path only
            proc.kill()
            proc.wait(timeout=10)
        for p in (sock, sock_dir / "daemon.log"):
            p.unlink(missing_ok=True)
        sock_dir.rmdir()


def _read_state_frame(sock: Path, timeout: float) -> dict:
    """Connect (with retry for the bind→listen window), send get_state,
    return the first valid ``state`` frame seen."""
    deadline = time.monotonic() + timeout
    last_err: Exception | None = None
    while time.monotonic() < deadline:
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
                s.settimeout(2.0)
                s.connect(str(sock))
                s.sendall(json.dumps({"v": 1, "type": "get_state"}).encode() + b"\n")
                buf = b""
                while time.monotonic() < deadline:
                    chunk = s.recv(65536)
                    if not chunk:
                        break
                    buf += chunk
                    while b"\n" in buf:
                        line, buf = buf.split(b"\n", 1)
                        frame = json.loads(line.decode())
                        if frame.get("type") == "state" and frame.get("v") == 1:
                            return frame
                last_err = AssertionError("connection closed before a state frame")
        except (ConnectionRefusedError, OSError) as exc:
            last_err = exc
            time.sleep(0.1)
    raise AssertionError(f"no state frame within {timeout}s: {last_err}")