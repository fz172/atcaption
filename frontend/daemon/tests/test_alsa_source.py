"""P1.12 — AlsaLiveSource tests against a fake ``arecord`` (B3 mechanism).

The real binary only exists on the Pi; here the *mechanism* is what matters:
subprocess spawn with the fixed argv, s16le frame re-emission, restart on
stream end, stderr overrun monitoring, clipping detection, teardown. The fake
is a stdlib-only python script (``FAKE_MODE`` env selects its behavior) so
every branch is deterministic and runs on macOS CI.
"""

from __future__ import annotations

import math
import stat
import struct
import time
from pathlib import Path

import pytest

from atcaption_daemon.audio.alsa import DEFAULT_DEVICE, AlsaLiveSource, AlsaSourceError
from atcaption_daemon.audio.base import FRAME_BYTES
from test_ipc_server import wait_until

FAKE_ARECORD = r"""#!/usr/bin/env python3
import math, os, struct, sys, time

mode = os.environ.get("FAKE_MODE", "emit_block")
count_file = os.environ.get("FAKE_COUNT_FILE")
spawn_n = 0
if count_file:
    try:
        spawn_n = int(open(count_file).read().strip() or 0)
    except (OSError, ValueError):
        spawn_n = 0
    try:
        open(count_file, "w").write(str(spawn_n + 1))
    except OSError:
        pass

def emit(seconds, amp=8000, freq=440.0):
    n = int(16000 * seconds)
    buf = bytearray()
    for i in range(n):
        v = int(amp * math.sin(2 * math.pi * freq * i / 16000))
        buf += struct.pack("<h", max(-32768, min(32767, v)))
    sys.stdout.buffer.write(bytes(buf))
    sys.stdout.buffer.flush()

if mode == "die_fast":
    sys.stderr.write("ALSA lib conf.c: Unknown PCM card: 99,0\n")
    sys.stderr.flush()
    time.sleep(0.05)
    sys.exit(2)
if mode == "exit_slow":
    time.sleep(0.6)
    emit(0.2)
    sys.exit(0)
if mode == "restart_twice":
    if spawn_n == 0:
        time.sleep(0.6)
        emit(0.2)
        sys.exit(0)
    emit(0.2)
    time.sleep(30)
if mode == "emit_overrun":
    emit(0.2)
    sys.stderr.write("Overrun....\n")
    sys.stderr.flush()
    emit(0.2)
    time.sleep(30)
if mode == "clip":
    emit(0.4, amp=32767)
    time.sleep(30)
if mode == "stamped_by_spawn":
    val = 1000 if spawn_n == 0 else 5000
    sys.stdout.buffer.write(struct.pack("<h", val) * int(16000 * 0.3))
    sys.stdout.buffer.flush()
    time.sleep(30)
emit(0.3)
time.sleep(30)  # emit_block: data sits in the pipe, child stays alive
"""

FRAMES_PER_02S = 6  # 0.2 s = 6400 B → 6 whole 960 B frames + 640 B remainder
FRAMES_PER_03S = 10  # 0.3 s = 9600 B → exactly 10 frames
FRAMES_PER_04S = 13  # 0.4 s = 12800 B → 13 frames + 320 B remainder


@pytest.fixture
def fake_arecord(tmp_path: Path, monkeypatch) -> Path:
    script = tmp_path / "fake-arecord"
    script.write_text(FAKE_ARECORD)
    script.chmod(script.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    monkeypatch.setenv("FAKE_MODE", "emit_block")
    monkeypatch.setenv("FAKE_COUNT_FILE", str(tmp_path / "spawn-count"))
    monkeypatch.delenv("FAKE_ARECORD_UNUSED", raising=False)
    return script


def make_source(fake: Path, **kw) -> AlsaLiveSource:
    kw.setdefault("open_probe_sec", 0.05)
    kw.setdefault("restart_delay_sec", 0.02)
    return AlsaLiveSource("plughw:1,0", arecord_bin=str(fake), **kw)


def expected_pcm(seconds: float, amp: int = 8000, freq: float = 440.0) -> bytes:
    """Byte-exact twin of the fake's emitter (same formula, same order)."""
    n = int(16000 * seconds)
    return b"".join(
        struct.pack("<h", max(-32768, min(32767, int(amp * math.sin(2 * math.pi * freq * i / 16000)))))
        for i in range(n)
    )


def collect(src: AlsaLiveSource, count: int) -> list[bytes]:
    it = src.frames()
    return [next(it) for _ in range(count)]


# ---------------------------------------------------------------------------
# happy path: frame contract + byte-exact audio
# ---------------------------------------------------------------------------


def test_frames_are_contract_sized_and_byte_exact(fake_arecord):
    src = make_source(fake_arecord)
    src.open()
    try:
        frames = collect(src, FRAMES_PER_03S)
    finally:
        src.close()
    assert all(len(f) == FRAME_BYTES for f in frames)
    assert b"".join(frames) == expected_pcm(0.3)[: FRAMES_PER_03S * FRAME_BYTES]
    assert b"".join(frames) != b"\x00" * (FRAMES_PER_03S * FRAME_BYTES)  # real audio


def test_describe_names_the_device(fake_arecord):
    src = make_source(fake_arecord)
    assert "plughw:1,0" in src.describe()
    assert "16000" in src.describe()
    d = AlsaLiveSource()  # no fake needed for describe
    assert d.device == DEFAULT_DEVICE == "default"


def test_close_is_idempotent_and_prompt(fake_arecord):
    src = make_source(fake_arecord)
    src.open()
    collect(src, 2)
    t0 = time.monotonic()
    src.close()
    src.close()  # idempotent
    assert time.monotonic() - t0 < 3.0
    assert src._proc is None


# ---------------------------------------------------------------------------
# device failures
# ---------------------------------------------------------------------------


def test_open_failure_reports_child_stderr(tmp_path, monkeypatch):
    monkeypatch.setenv("FAKE_MODE", "die_fast")
    fake = tmp_path / "fake-arecord"
    fake.write_text(FAKE_ARECORD)
    fake.chmod(0o755)
    src = AlsaLiveSource("card99", arecord_bin=str(fake), open_probe_sec=1.0)
    with pytest.raises(AlsaSourceError, match="Unknown PCM card"):
        src.open()
    assert src._proc is None  # no zombie left behind


# ---------------------------------------------------------------------------
# restarts (§5 continuity)
# ---------------------------------------------------------------------------


def test_stream_end_restarts_and_resumes(fake_arecord, tmp_path, monkeypatch):
    monkeypatch.setenv("FAKE_MODE", "restart_twice")
    src = make_source(fake_arecord, max_restarts=1)
    diags: list[tuple[str, str]] = []
    src.diagnostics_hook = lambda level, msg: diags.append((level, msg))
    src.open()
    try:
        # spawn 1: 0.2 s then exit → restart → spawn 2: 0.2 s then block.
        frames = collect(src, FRAMES_PER_02S * 2)
    finally:
        src.close()
    assert all(len(f) == FRAME_BYTES for f in frames)
    assert src.restart_count == 1
    warns = [m for lvl, m in diags if lvl == "warn" and "restarting arecord" in m]
    assert len(warns) == 1 and "(1/1)" in warns[0]
    assert int((tmp_path / "spawn-count").read_text()) == 2  # the child really respawned


def test_restart_budget_exhausted_raises(tmp_path, monkeypatch):
    monkeypatch.setenv("FAKE_MODE", "exit_slow")
    fake = tmp_path / "fake-arecord"
    fake.write_text(FAKE_ARECORD)
    fake.chmod(0o755)
    src = make_source(fake, max_restarts=0)
    src.open()
    try:
        frames = collect(src, FRAMES_PER_02S)  # the one clean burst
        with pytest.raises(AlsaSourceError, match="restart budget is exhausted"):
            next(src.frames())  # EOF → no budget → error (runtime badges it)
    finally:
        src.close()
    assert len(frames) == FRAMES_PER_02S


# ---------------------------------------------------------------------------
# monitoring: overruns + clipping (§5 diagnostics)
# ---------------------------------------------------------------------------


def test_overrun_stderr_becomes_warn_diagnostic(fake_arecord, monkeypatch):
    monkeypatch.setenv("FAKE_MODE", "emit_overrun")
    src = make_source(fake_arecord)
    diags: list[tuple[str, str]] = []
    src.diagnostics_hook = lambda level, msg: diags.append((level, msg))
    src.open()
    try:
        collect(src, FRAMES_PER_02S)
        assert wait_until(lambda: any("overrun" in m.lower() for _, m in diags), timeout=3.0), diags
        lvl, msg = next((lvl, m) for lvl, m in diags if "overrun" in m.lower())
        assert lvl == "warn" and "plughw:1,0" in msg
    finally:
        src.close()


def test_clipping_detected_and_throttled(fake_arecord, monkeypatch):
    monkeypatch.setenv("FAKE_MODE", "clip")
    src = make_source(fake_arecord, clip_throttle_sec=999)  # one diag per run
    diags: list[tuple[str, str]] = []
    src.diagnostics_hook = lambda level, msg: diags.append((level, msg))
    src.open()
    try:
        collect(src, FRAMES_PER_04S)
        assert wait_until(lambda: any("clipping" in m for _, m in diags), timeout=3.0), diags
        assert src.clip_count >= 1
        assert src.last_peak >= int(0.99 * 32767)
        lvl, msg = next((lvl, m) for lvl, m in diags if "clipping" in m)
        assert lvl == "warn" and "dBFS" in msg
    finally:
        src.close()


def test_quiet_audio_never_clips(fake_arecord):
    src = make_source(fake_arecord)  # emit_block = 8000-amp sine ≈ -12 dBFS
    src.open()
    try:
        collect(src, FRAMES_PER_03S)
        time.sleep(0.1)
        assert src.clip_count == 0
        assert src.last_peak < int(0.99 * 32767)
    finally:
        src.close()


def test_broken_diagnostics_hook_does_not_kill_capture(fake_arecord, monkeypatch):
    monkeypatch.setenv("FAKE_MODE", "clip")
    src = make_source(fake_arecord, clip_throttle_sec=0.0)
    src.diagnostics_hook = lambda level, msg: (_ for _ in ()).throw(RuntimeError("sink down"))
    src.open()
    try:
        # clipping fires on every chunk (throttle 0) → hook raises → swallowed
        frames = collect(src, FRAMES_PER_04S)
        assert len(frames) == FRAMES_PER_04S
    finally:
        src.close()


def test_diagnostics_hook_survives_no_hook(fake_arecord, monkeypatch):
    monkeypatch.setenv("FAKE_MODE", "clip")
    src = make_source(fake_arecord)
    assert src.diagnostics_hook is None  # base-class default
    src.open()
    try:
        collect(src, FRAMES_PER_04S)  # _diag() no-ops without a hook
        assert src.clip_count >= 1
    finally:
        src.close()


def test_odd_byte_pipe_chunks_do_not_misalign_clipping():
    src = AlsaLiveSource("default")
    # Build two 960-byte frames of quiet audio (amplitude 1000 s16le), split at an odd byte offset.
    frame = struct.pack("<h", 1000) * (FRAME_BYTES // 2)
    pcm = frame + frame
    odd_chunks = [pcm[:3], pcm[3:965], pcm[965:]]

    class FakeStdout:
        def __init__(self, chunks):
            self._chunks = list(chunks)

        def read1(self, n):
            return self._chunks.pop(0) if self._chunks else b""

        def close(self):
            pass

    class FakeProc:
        def __init__(self, chunks):
            self.stdout = FakeStdout(chunks)
            self.stderr = None
            self.returncode = 0

        def poll(self):
            return None

        def wait(self, timeout=None):
            return 0

    src._proc = FakeProc(odd_chunks)
    src._spawned_at = time.monotonic()
    src._max_restarts = 0
    it = src.frames()
    out = [next(it), next(it)]
    assert out == [frame, frame]
    assert src.clip_count == 0
    assert src.last_peak == 1000


def test_restart_clears_leftover_odd_bytes(monkeypatch):
    src = AlsaLiveSource("default", max_restarts=1, restart_delay_sec=0.0)
    frame = struct.pack("<h", 500) * (FRAME_BYTES // 2)

    class FakeStdout:
        def __init__(self, chunks):
            self._chunks = list(chunks)

        def read1(self, n):
            return self._chunks.pop(0) if self._chunks else b""

        def close(self):
            pass

    class FakeProc:
        def __init__(self, chunks):
            self.stdout = FakeStdout(chunks)
            self.stderr = None
            self.returncode = 1

        def poll(self):
            return None

        def terminate(self):
            self.returncode = -15

        def kill(self):
            self.returncode = -9

        def wait(self, timeout=None):
            return 1

    # First child dies leaving 3 odd bytes; second child delivers clean frames.
    procs = [FakeProc([b"\x01\x02\x03"]), FakeProc([frame])]
    monkeypatch.setattr(src, "_spawn", lambda: procs.pop(0))
    src._proc = procs.pop(0)
    src._spawned_at = time.monotonic()

    it = src.frames()
    got = next(it)
    assert got == frame
    src.close()


def test_pause_stops_arecord_discards_buffered_frames_and_resume_spawns_fresh(
    fake_arecord, tmp_path, monkeypatch
):
    monkeypatch.setenv("FAKE_MODE", "stamped_by_spawn")
    src = make_source(fake_arecord, max_restarts=0)
    diags: list[tuple[str, str]] = []
    src.diagnostics_hook = lambda level, msg: diags.append((level, msg))
    src.open()
    try:
        it = src.frames()
        first = next(it)
        second = next(it)
        assert struct.unpack_from("<h", first)[0] == 1000
        assert struct.unpack_from("<h", second)[0] == 1000

        src.pause()
        assert src._proc is None
        assert len(src._buf) == 0
        assert src.restart_count == 0
        assert not [d for d in diags if d[0] in ("warn", "error")]

        src.resume()
        assert src._proc is not None
        assert int((tmp_path / "spawn-count").read_text()) == 2

        resumed = next(it)
        assert struct.unpack_from("<h", resumed)[0] == 5000
    finally:
        src.close()
