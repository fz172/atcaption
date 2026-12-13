"""P1.3 tests: ``crispasr --server`` supervisor (REQUIREMENTS §6.1).

The real binary is never needed: ``command_factory`` swaps in a tiny Python
HTTP fake that speaks just enough of the server contract (``GET /health`` →
``{"status": "ok"}``) to drive the supervisor through spawn, readiness,
crash, hang, backoff, and clean-shutdown paths — including a real ``SIGKILL``
of the child mid-session (the P1.3 done-when).

Fake-child modes (argv: ``mode port [marker]``):

* ``healthy``      — serves /health ok forever
* ``crash-once``   — gen 1 serves then ``os._exit(1)`` after 1.0 s; gen 2+ healthy
* ``crash-always`` — every generation serves, then dies after 1.0 s
* ``sick-after``   — gen 1 serves ok, then starts 500-ing after 1.2 s (hang
                     simulation); gen 2+ healthy forever
* ``always-die``   — exits immediately (never binds)
* ``no-serve``     — sleeps forever without binding (start-timeout case)

``gen`` comes from a marker file the supervisor's respawns bump, so
generation-dependent modes survive restarts.
"""

from __future__ import annotations

import logging
import os
import re
import signal
import sys
import threading
import time
from pathlib import Path

import pytest

from atcaption_daemon.stt.supervisor import (
    STATE_READY,
    STATE_RESTARTING,
    STATE_STARTING,
    STATE_STOPPED,
    CrispAsrServerSupervisor,
    ServerNotReady,
    ServerSpec,
)

QUIET = logging.getLogger("test.supervisor")
QUIET.propagate = False

FAKE_CHILD = r"""
import json, os, sys, threading, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

mode, port = sys.argv[1], int(sys.argv[2])
marker = Path(sys.argv[3]) if len(sys.argv) > 3 else None

gen = 1
if marker is not None:
    try:
        gen = int(marker.read_text())
    except OSError:
        pass
    marker.write_text(str(gen + 1))

SICK = {"v": False}

class H(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == "/health" and not SICK["v"]:
            body = json.dumps({"status": "ok", "backend": "fake"}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        else:
            self.send_response(500)
            self.end_headers()
    def log_message(self, *args):
        pass

def later(fn, delay):
    threading.Thread(target=fn, args=(delay,), daemon=True).start()

def die(delay):
    time.sleep(delay)
    os._exit(1)  # simulates kill -9 / hard crash

def go_sick(_delay):
    time.sleep(_delay)
    SICK["v"] = True

if mode == "always-die":
    os._exit(1)
if mode == "no-serve":
    time.sleep(3600)
if mode == "crash-once" and gen == 1:
    later(die, 1.0)
if mode == "crash-always":
    later(die, 1.0)
if mode == "sick-after" and gen == 1:
    later(go_sick, 1.2)

ThreadingHTTPServer(("127.0.0.1", port), H).serve_forever()
"""


def wait_until(pred, timeout: float = 15.0, interval: float = 0.02) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pred():
            return True
        time.sleep(interval)
    return False


def _proc_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except (ProcessLookupError, PermissionError):
        return False


@pytest.fixture
def fake_env(tmp_path: Path):
    """Executable fake child script + dummy model + spec/command factories."""
    script = tmp_path / "fake_crispasr"
    script.write_text("#!/usr/bin/env python3\n" + FAKE_CHILD)
    script.chmod(0o755)
    model = tmp_path / "model.gguf"
    model.write_bytes(b"\0" * 16)
    marker = tmp_path / "gen.marker"

    def make_spec(**kw) -> ServerSpec:
        return ServerSpec(binary=script, model=model, **kw)

    def factory(mode: str, ports: list[int] | None = None):
        def _factory(spec: ServerSpec, port: int) -> list[str]:
            if ports is not None:
                ports.append(port)
            return [sys.executable, str(script), mode, str(port), str(marker)]

        return _factory

    return make_spec, factory, marker


def make_supervisor(spec, factory, **kw) -> CrispAsrServerSupervisor:
    kw.setdefault("logger", QUIET)
    kw.setdefault("health_interval", 0.05)
    kw.setdefault("steady_health_interval", 0.1)
    kw.setdefault("backoff", (0.02, 0.05, 0.1, 0.2))
    kw.setdefault("stable_reset_sec", 30.0)
    return CrispAsrServerSupervisor(spec, command_factory=factory, **kw)


class RestartLogCapture(logging.Handler):
    """Collects the supervisor's planned-backoff warning lines."""

    def __init__(self) -> None:
        super().__init__(level=logging.WARNING)
        self.delays: list[float] = []

    def emit(self, record: logging.LogRecord) -> None:
        m = re.search(r"restart #\d+ in ([\d.]+)s", record.getMessage())
        if m:
            self.delays.append(float(m.group(1)))


# ---------------------------------------------------------------------------
# spec validation & basic surface
# ---------------------------------------------------------------------------


def test_spec_rejects_missing_binary_or_model(tmp_path):
    good = tmp_path / "bin"
    good.write_text("#!/bin/sh\n")
    good.chmod(0o755)
    model = tmp_path / "m.gguf"
    model.write_bytes(b"x")
    with pytest.raises(ValueError, match="not executable"):
        ServerSpec(binary=tmp_path / "nope", model=model)
    not_exec = tmp_path / "plain"
    not_exec.write_text("x")
    with pytest.raises(ValueError, match="not executable"):
        ServerSpec(binary=not_exec, model=model)
    with pytest.raises(ValueError, match="model file not found"):
        ServerSpec(binary=good, model=tmp_path / "missing.gguf")


def test_base_url_requires_ready(fake_env):
    make_spec, factory, _ = fake_env
    sup = make_supervisor(make_spec(), factory("healthy"))
    with pytest.raises(ServerNotReady):
        _ = sup.base_url
    assert sup.state == STATE_STOPPED
    assert sup.pid is None


def test_start_becomes_ready_with_timing_and_transitions(fake_env):
    make_spec, factory, _ = fake_env
    transitions: list[tuple[str, str]] = []
    sup = make_supervisor(
        make_spec(),
        factory("healthy"),
        on_state_change=lambda old, new, detail: transitions.append((old, new)),
    )
    try:
        sup.start()
        assert sup.state == STATE_READY
        assert transitions == [
            (STATE_STOPPED, STATE_STARTING),
            (STATE_STARTING, STATE_READY),
        ]
        assert sup.startup_sec is not None and sup.startup_sec > 0
        assert sup.health()["status"] == "ok"
        assert sup.base_url.startswith("http://127.0.0.1:")
        assert sup.pid is not None and sup.pid > 0
    finally:
        sup.stop()
    assert sup.state == STATE_STOPPED


def test_default_command_matches_spec_section_6_1(fake_env):
    make_spec, factory, _ = fake_env
    spec = make_spec(host="127.0.0.1", language="en")
    sup = make_supervisor(spec, factory("healthy"))
    cmd = sup._default_command(spec, 4321)
    assert cmd[1:] == [
        "--server",
        "-m",
        str(spec.model),
        "-l",
        "en",
        "--host",
        "127.0.0.1",
        "--port",
        "4321",
        "--transcript-mode",
        "clean",
    ]
    verbatim = ServerSpec(binary=spec.binary, model=spec.model, transcript_mode="verbatim")
    assert "--transcript-mode" in sup._default_command(verbatim, 1)
    assert sup._default_command(verbatim, 1)[10:12] == ["--transcript-mode", "verbatim"]
    no_warm = ServerSpec(binary=spec.binary, model=spec.model, warmup=False)
    assert sup._default_command(no_warm, 1)[-1] == "--no-warmup"
    extra = ServerSpec(binary=spec.binary, model=spec.model, extra_args=("--server-workers", "2"))
    assert sup._default_command(extra, 1)[-2:] == ["--server-workers", "2"]


def test_port_zero_picks_free_port(fake_env):
    make_spec, factory, _ = fake_env
    ports: list[int] = []
    sup = make_supervisor(make_spec(port=0), factory("healthy", ports))
    try:
        sup.start()
        assert ports and ports[0] > 0
        assert f":{ports[0]}" in sup.base_url
        assert sup.health()["status"] == "ok"
    finally:
        sup.stop()


# ---------------------------------------------------------------------------
# crash / hang recovery (the P1.3 done-when)
# ---------------------------------------------------------------------------


def test_kill9_mid_session_recovers_without_daemon_restart(fake_env):
    """The done-when, literally: SIGKILL the child; the supervisor recovers."""
    make_spec, factory, _ = fake_env
    sup = make_supervisor(make_spec(), factory("healthy"))
    try:
        sup.start()
        victim = sup.pid
        os.kill(victim, signal.SIGKILL)  # crash mid-session
        sup.poke()  # what the request-failure path does
        assert wait_until(lambda: sup.state == STATE_READY and sup.restart_count >= 1)
        assert sup.pid is not None and sup.pid != victim  # a NEW child
        assert sup.health()["status"] == "ok"
    finally:
        sup.stop()


def test_watchdog_detects_crash_without_poke(fake_env):
    """No poke: the steady-interval watchdog still notices a dead child."""
    make_spec, factory, _ = fake_env
    sup = make_supervisor(make_spec(), factory("crash-once"))
    try:
        sup.start()
        # Child dies on its own ~1.0 s after spawn; the watchdog (0.1 s
        # cadence) must respawn it — gen 2 serves healthily forever.
        assert wait_until(lambda: sup.state == STATE_READY and sup.restart_count >= 1)
        assert sup.health()["status"] == "ok"
    finally:
        sup.stop()


def test_hung_server_is_restarted(fake_env):
    """/health starts 500-ing while the process lives → hung → restarted."""
    make_spec, factory, _ = fake_env
    sup = make_supervisor(
        make_spec(), factory("sick-after"), health_fail_limit=1, health_timeout=10.0
    )
    try:
        sup.start()  # healthy at first
        assert sup.state == STATE_READY
        # Gen 1 goes sick after 1.2 s; one failed probe → restart → gen 2 healthy.
        assert wait_until(lambda: sup.state == STATE_READY and sup.restart_count >= 1)
        assert sup.health()["status"] == "ok"
    finally:
        sup.stop()


def test_backoff_grows_on_crash_loop_and_stop_interrupts(fake_env):
    make_spec, factory, _ = fake_env
    cap = RestartLogCapture()
    QUIET.addHandler(cap)
    try:
        sup = make_supervisor(
            make_spec(),
            factory("crash-always"),
            steady_health_interval=0.05,
            backoff=(0.02, 0.04, 0.08),
        )
        sup.start()  # ready within the first 1.0 s window
        assert wait_until(lambda: sup.restart_count >= 3, timeout=25)
        sup.stop()  # must not hang even mid-recovery
        assert sup.state == STATE_STOPPED
    finally:
        QUIET.removeHandler(cap)
    # Planned delays come from the ladder and grow monotonically (capped).
    assert len(cap.delays) >= 3
    assert cap.delays[0] == pytest.approx(0.02)
    assert cap.delays[1] == pytest.approx(0.04)
    assert all(b >= a for a, b in zip(cap.delays, cap.delays[1:]))


def test_start_timeout_cleans_up_child(fake_env):
    make_spec, factory, _ = fake_env
    sup = make_supervisor(
        make_spec(), factory("no-serve"), health_timeout=0.5, health_interval=0.05
    )
    with pytest.raises(TimeoutError):
        sup.start()
    assert sup.state == STATE_STOPPED
    assert sup.pid is None  # the sleeping child was terminated


def test_stop_terminates_child_and_watchdog(fake_env):
    make_spec, factory, _ = fake_env
    sup = make_supervisor(make_spec(), factory("healthy"))
    sup.start()
    pid = sup.pid
    sup.stop()
    assert sup.state == STATE_STOPPED
    assert sup.pid is None
    assert wait_until(lambda: not _proc_alive(pid), timeout=2.0)
    assert not [t for t in threading.enumerate() if t.name == "crispasr-watchdog"]


def test_wait_ready_since_pid_waits_for_new_child(fake_env):
    """After kill+poke, wait_ready(since_pid=…) blocks until the NEW child is up."""
    make_spec, factory, _ = fake_env
    sup = make_supervisor(make_spec(), factory("healthy"))
    try:
        sup.start()
        victim = sup.pid
        assert sup.wait_ready(timeout=1.0) is True  # already ready, no pid constraint
        os.kill(victim, signal.SIGKILL)
        sup.poke()
        # State can still read "ready" for a moment after the kill; the
        # since_pid guard must not return until a different child is ready.
        assert sup.wait_ready(timeout=15, since_pid=victim) is True
        assert sup.pid != victim
        assert sup.restart_count >= 1
    finally:
        sup.stop()
    assert sup.wait_ready(timeout=0.5) is False  # stopped → immediately False


def test_callback_exception_does_not_break_supervisor(fake_env):
    make_spec, factory, _ = fake_env

    def bad_cb(old, new, detail):
        raise RuntimeError("callback bug")

    sup = make_supervisor(make_spec(), factory("healthy"), on_state_change=bad_cb)
    try:
        sup.start()
        assert sup.state == STATE_READY
    finally:
        sup.stop()


def test_failed_respawn_returns_to_restarting_state(fake_env):
    """If respawn fails readiness, state resets from STARTING back to RESTARTING."""
    make_spec, factory, _ = fake_env
    sup = make_supervisor(
        make_spec(),
        factory("always-die"),
        health_timeout=0.4,
        backoff=(0.01,),
    )
    sup._set_state(STATE_READY, "simulated")
    sup._recover("simulated crash")
    assert sup.state == STATE_RESTARTING
    assert sup.pid is None


def test_wait_ready_not_blocked_during_slow_respawn(fake_env):
    """wait_ready(timeout=...) must honor its short timeout even while respawn waits."""
    make_spec, factory, _ = fake_env
    sup = make_supervisor(
        make_spec(),
        factory("no-serve"),
        health_timeout=5.0,
        backoff=(0.01,),
    )
    t = threading.Thread(target=lambda: sup._recover("simulated"), daemon=True)
    t.start()
    assert wait_until(lambda: sup.state == STATE_STARTING, timeout=2.0)
    t0 = time.monotonic()
    assert sup.wait_ready(timeout=0.15) is False
    elapsed = time.monotonic() - t0
    assert elapsed < 1.0
    sup.stop()
    t.join(timeout=2.0)
