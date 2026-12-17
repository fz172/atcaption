"""``crispasr --server`` lifecycle supervisor (REQUIREMENTS §6.1, task P1.3).

The daemon never loads the model itself: it spawns ``crispasr --server`` as a
child process, waits for ``GET /health`` to report ready, and keeps the child
alive for the daemon's lifetime. The model loads once at server start and
stays resident — no per-utterance reload (§6.1, §14 Q11).

Responsibilities:

* **Spawn** with the resolved binary/model/port (§6.1: ``-m model.gguf
  -l en --port …``); ``port=0`` picks a free ephemeral port (dev-friendly;
  production pins it via config).
* **Wait-ready**: poll ``/health`` until the server answers ``{"status":
  "ok"}``; ready-to-transcribe is logged with wall-clock timing (done-when).
* **Crash recovery**: a watchdog thread notices a dead or hung child
  (``kill -9`` mid-session must recover without a daemon restart — done-when)
  and restarts it with exponential backoff. The backoff ladder only resets
  after ``stable_reset_sec`` of continuously-healthy service, so a
  crash-looping server keeps backing off.
* **Clean shutdown**: SIGTERM → grace → SIGKILL, watchdog joined.

State transitions are announced through ``on_state_change(old, new, detail)``
so the pipeline can emit ``status`` IPC events (§7.1) without the supervisor
knowing anything about IPC.

Pure stdlib (``subprocess``, ``threading``, ``urllib``) — §12.4 dependency
discipline applies to the whole daemon.
"""

from __future__ import annotations

import json
import logging
import os
import signal
import socket
import subprocess
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Sequence

__all__ = [
    "STATE_RESTARTING",
    "STATE_READY",
    "STATE_STARTING",
    "STATE_STOPPED",
    "STATE_STOPPING",
    "CrispAsrServerSupervisor",
    "ServerNotReady",
    "ServerSpec",
]

# -- states ------------------------------------------------------------------

STATE_STOPPED = "stopped"
STATE_STARTING = "starting"
STATE_READY = "ready"
STATE_RESTARTING = "restarting"  # child died; waiting out backoff / respawning
STATE_STOPPING = "stopping"

_LOG = logging.getLogger("atcaption_daemon.stt.supervisor")

#: Callback invoked on state transitions: (old_state, new_state, detail).
StateCallback = Callable[[str, str, str], None]


class ServerNotReady(RuntimeError):
    """A request was attempted while the server is not in ``ready`` state."""


@dataclass(frozen=True, slots=True)
class ServerSpec:
    """How to spawn the ``crispasr --server`` child (§6.1)."""

    binary: Path
    model: Path
    host: str = "127.0.0.1"
    port: int = 0  # 0 → pick a free ephemeral port
    language: str = "en"
    transcript_mode: str = "clean"
    warmup: bool = True  # False → pass --no-warmup (faster start, slower first request)
    threads: int | None = None  # compute threads (--threads N; Pi 5 runs 2-3 alongside gen_gdl90)
    extra_args: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        # Fail fast at construction, not at spawn time.
        if not self.binary.is_file() or not os.access(self.binary, os.X_OK):
            raise ValueError(f"crispasr binary not executable: {self.binary}")
        if not self.model.is_file():
            raise ValueError(f"model file not found: {self.model}")
        if self.threads is not None and (isinstance(self.threads, bool) or self.threads <= 0):
            raise ValueError(f"threads must be a positive int, got {self.threads!r}")


def _free_port(host: str) -> int:
    """Ask the OS for an unused TCP port (small TOCTOU race; acceptable)."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind((host, 0))
        return int(s.getsockname()[1])


def _http_get_json(url: str, timeout: float) -> dict:
    req = urllib.request.Request(url, method="GET")
    with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 — fixed localhost URL
        return json.loads(resp.read().decode("utf-8"))


class CrispAsrServerSupervisor:
    """Supervises one ``crispasr --server`` child process.

    Usage::

        sup = CrispAsrServerSupervisor(ServerSpec(binary=..., model=...))
        sup.start()                       # blocking; raises on start timeout
        ...                               # sup.base_url for requests
        sup.stop()                        # clean shutdown (also a context manager)

    Thread-safe: the watchdog thread, ``start()``/``stop()`` callers, and
    request-error ``poke()`` calls all serialize on one lock. Callbacks run
    on the watchdog thread or the caller's thread and must not call back
    into the supervisor.
    """

    def __init__(
        self,
        spec: ServerSpec,
        *,
        logger: logging.Logger | None = None,
        # Max seconds to wait for the child to become ready (model load +
        # warmup). Pi 5 target is ~5 s (§6.1); 180 s covers slow dev machines
        # and a cold page cache without masking a true hang.
        health_timeout: float = 180.0,
        # Poll interval while waiting for readiness.
        health_interval: float = 0.25,
        # Watchdog cadence once ready: child liveness + /health ping. A hung
        # server is detected within ~2 × this interval.
        steady_health_interval: float = 5.0,
        # Consecutive failed /health pings before declaring the server hung
        # and restarting it (tolerates transient blips).
        health_fail_limit: int = 2,
        # Restart backoff ladder (seconds); the last value caps repeats.
        backoff: Sequence[float] = (0.5, 1.0, 2.0, 4.0, 8.0, 15.0, 30.0),
        # After this much continuously-ready time the backoff ladder resets,
        # so an isolated crash restarts quickly again.
        stable_reset_sec: float = 60.0,
        on_state_change: StateCallback | None = None,
        # Test seam: override the child command. Receives (spec, port).
        command_factory: Callable[[ServerSpec, int], list[str]] | None = None,
    ) -> None:
        if not spec.binary.is_file() or not os.access(spec.binary, os.X_OK):
            raise ValueError(f"crispasr binary not executable: {spec.binary}")
        if not spec.model.is_file():
            raise ValueError(f"model file not found: {spec.model}")

        self._spec = spec
        self._log = logger or _LOG
        self._health_timeout = health_timeout
        self._health_interval = health_interval
        self._steady_interval = steady_health_interval
        self._health_fail_limit = max(1, health_fail_limit)
        self._backoff = tuple(backoff) or (1.0,)
        self._stable_reset_sec = stable_reset_sec
        self._on_state_change = on_state_change
        self._command_factory = command_factory or self._default_command

        self._lock = threading.RLock()
        self._state = STATE_STOPPED
        self._child: subprocess.Popen[bytes] | None = None
        self._port = spec.port
        self._watchdog: threading.Thread | None = None
        self._wake = threading.Event()
        self._stop_requested = False
        self._consecutive_failures = 0
        self._ready_since: float | None = None
        self._health_fails = 0
        self._last_error: str | None = None

        # Diagnostics (consumed by the status/diagnostics events, §7.1/§9).
        self.startup_sec: float | None = None  # last spawn → ready wall time
        self.restart_count = 0

    # -- public API ------------------------------------------------------------

    @property
    def state(self) -> str:
        with self._lock:
            return self._state

    @property
    def base_url(self) -> str:
        """``http://host:port`` of the supervised server (valid when ready)."""
        with self._lock:
            if self._state != STATE_READY:
                raise ServerNotReady(f"server state is {self._state!r}, not ready")
            return f"http://{self._spec.host}:{self._port}"

    @property
    def pid(self) -> int | None:
        with self._lock:
            return self._child.pid if self._child is not None else None

    @property
    def last_error(self) -> str | None:
        with self._lock:
            return self._last_error

    def start(self) -> None:
        """Spawn the child and block until ready. No-op when already ready."""
        with self._lock:
            if self._state == STATE_READY:
                return
            if self._state != STATE_STOPPED:
                raise ServerNotReady(f"cannot start from state {self._state!r}")
            self._stop_requested = False
            self._set_state(STATE_STARTING, "spawning child")
            try:
                self._spawn_locked()
            except OSError as exc:
                self._last_error = f"spawn failed: {exc}"
                self._set_state(STATE_STOPPED, self._last_error)
                raise
            child = self._child
            assert child is not None
        ok = self._wait_ready(child, self._health_timeout)
        with self._lock:
            if self._stop_requested:
                self._terminate_child_locked("stop requested")
                self._set_state(STATE_STOPPED, "stopped")
                raise ServerNotReady("server stopped during startup")
            if not ok:
                self._terminate_child_locked("start timeout")
                self._set_state(STATE_STOPPED, self._last_error or "start timeout")
                raise TimeoutError(
                    f"crispasr server not ready within {self._health_timeout}s "
                    f"({_last(self._last_error)})"
                )
            self._ready_since = time.monotonic()
            self._set_state(STATE_READY, f"ready in {self.startup_sec:.2f}s")
            self._log.info("server ready to transcribe in %.2fs", self.startup_sec or 0.0)
            self._ensure_watchdog_locked()

    def stop(self, grace_sec: float = 5.0) -> None:
        """Clean shutdown: SIGTERM → grace → SIGKILL; stops the watchdog.

        Safe to call while a recovery is mid-flight: the flag is set
        lock-free first, so in-flight wait loops notice it within one poll
        interval instead of blocking on the supervisor lock.
        """
        self._stop_requested = True
        self._wake.set()
        wd = None
        with self._lock:
            wd = self._watchdog
            self._watchdog = None
            self._terminate_child_locked("stop requested", grace_sec=grace_sec)
            self._ready_since = None
            self._set_state(STATE_STOPPED, "stopped")
        # Join OUTSIDE the lock: the watchdog needs the lock to observe
        # _stop_requested and exit its current phase.
        if wd is not None:
            wd.join(timeout=grace_sec + 1.0)

    def poke(self) -> None:
        """Wake the watchdog for an immediate liveness check.

        The request path calls this when a request fails (connection refused /
        timeout) so ``kill -9`` recovery is immediate instead of waiting up to
        ``steady_health_interval`` (P1.3 done-when). Recovery itself is
        asynchronous — pair with :meth:`wait_ready` when the caller needs the
        new child up before retrying.
        """
        self._wake.set()

    def wait_ready(self, timeout: float = 180.0, since_pid: int | None = None) -> bool:
        """Block until the server is ready.

        With ``since_pid``, also requires the running child to be a *different*
        process — i.e. a crash→respawn cycle completed (the pipeline uses this
        after ``poke()`` following a ``ServerUnavailable``). Returns False on
        timeout or when :meth:`stop` was requested.
        """
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            with self._lock:
                if self._stop_requested:
                    return False
                pid = self._child.pid if self._child is not None else None
                ready = self._state == STATE_READY
            if ready and (since_pid is None or pid != since_pid):
                return True
            time.sleep(0.05)
        return False

    def health(self, timeout: float = 2.0) -> dict:
        """One-shot ``GET /health`` (diagnostics corner, §9). Raises on error."""
        with self._lock:
            if self._port == 0:
                raise ServerNotReady("server has not been spawned (no port)")
            port = self._port
        url = f"http://{self._spec.host}:{port}/health"
        return _http_get_json(url, timeout)

    def __enter__(self) -> "CrispAsrServerSupervisor":
        self.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self.stop()

    # -- internals: spawning ----------------------------------------------------

    def _default_command(self, spec: ServerSpec, port: int) -> list[str]:
        cmd = [
            str(spec.binary),
            "--server",
            "-m",
            str(spec.model),
            "-l",
            spec.language,
            "--host",
            spec.host,
            "--port",
            str(port),
        ]
        if spec.transcript_mode:
            cmd.extend(["--transcript-mode", spec.transcript_mode])
        if spec.threads is not None:
            cmd.extend(["--threads", str(spec.threads)])
        if not spec.warmup:
            cmd.append("--no-warmup")
        cmd.extend(spec.extra_args)
        return cmd

    def _spawn_locked(self) -> None:
        if self._port == 0:
            self._port = _free_port(self._spec.host)
        cmd = self._command_factory(self._spec, self._port)
        self._log.info("spawning crispasr server: %s", " ".join(cmd))
        self._child = subprocess.Popen(
            cmd,
            stdout=None,  # inherit daemon stdio (systemd/journald on the Pi)
            stderr=None,
            stdin=subprocess.DEVNULL,
        )
        self._log.debug("child pid=%d", self._child.pid)

    def _terminate_child_locked(self, reason: str, grace_sec: float = 5.0) -> None:
        child = self._child
        self._child = None
        if child is None or child.poll() is not None:
            return
        self._log.warning("terminating child pid=%d (%s)", child.pid, reason)
        try:
            child.send_signal(signal.SIGTERM)
        except (ProcessLookupError, OSError):
            return
        try:
            child.wait(timeout=grace_sec)
        except subprocess.TimeoutExpired:
            self._log.warning("child pid=%d ignored SIGTERM; sending SIGKILL", child.pid)
            try:
                child.kill()
                child.wait(timeout=grace_sec)
            except (subprocess.TimeoutExpired, OSError):
                pass

    # -- internals: readiness ---------------------------------------------------

    def _probe_health(self, expected_child: subprocess.Popen[bytes] | None = None) -> bool:
        """One /health probe without holding ``self._lock`` across HTTP I/O."""
        with self._lock:
            child = self._child
            if expected_child is not None and child is not expected_child:
                return False
            if child is None or child.poll() is not None or self._port == 0:
                return False
            url = f"http://{self._spec.host}:{self._port}/health"
            timeout = min(2.0, self._health_interval * 4)

        err: str | None = None
        try:
            doc = _http_get_json(url, timeout)
            ok = doc.get("status") == "ok"
            if not ok:
                err = f"health: status={doc.get('status')!r}"
        except (urllib.error.URLError, OSError, ValueError) as exc:
            err = f"health: {exc}"
            ok = False

        with self._lock:
            if self._child is not child:
                return False
            if ok:
                self._health_fails = 0
                self._last_error = None
            else:
                self._health_fails += 1
                self._last_error = err
        return ok

    def _wait_ready(self, child: subprocess.Popen[bytes], timeout: float) -> bool:
        t0 = time.monotonic()
        deadline = t0 + timeout
        while time.monotonic() < deadline:
            with self._lock:
                if self._stop_requested:
                    self._last_error = "stop requested while waiting for readiness"
                    return False
                if self._child is not child:
                    return False
                if child.poll() is not None:
                    self._last_error = f"child exited early (rc={child.returncode})"
                    return False
            if self._probe_health(expected_child=child):
                with self._lock:
                    if self._stop_requested or self._child is not child:
                        return False
                    self.startup_sec = time.monotonic() - t0
                    return True
            time.sleep(self._health_interval)
        with self._lock:
            self._last_error = self._last_error or "health timeout"
        return False

    # -- internals: watchdog ----------------------------------------------------

    def _ensure_watchdog_locked(self) -> None:
        if self._watchdog is None or not self._watchdog.is_alive():
            self._watchdog = threading.Thread(
                target=self._watchdog_loop, name="crispasr-watchdog", daemon=True
            )
            self._watchdog.start()

    def _watchdog_loop(self) -> None:
        while not self._stop_requested:
            self._wake.wait(self._steady_interval)
            self._wake.clear()
            if self._stop_requested:
                return
            self._watchdog_tick()

    def _watchdog_tick(self) -> None:
        detail: str | None = None
        do_probe = False
        child: subprocess.Popen[bytes] | None = None
        with self._lock:
            if self._stop_requested or self._state == STATE_STOPPED:
                return
            child = self._child
            dead = child is None or child.poll() is not None
            if dead:
                rc = child.returncode if child is not None else None
                detail = f"child died (rc={rc})" if child is not None else "no child"
                self._last_error = detail
            elif self._state == STATE_READY:
                do_probe = True
            else:
                return  # starting/restarting — recovery owns the transition

        if do_probe:
            self._probe_health(expected_child=child)
            with self._lock:
                if self._stop_requested or self._state != STATE_READY or self._child is not child:
                    return
                if child is None or child.poll() is not None:
                    rc = child.returncode if child is not None else None
                    detail = f"child died (rc={rc})" if child is not None else "no child"
                    self._last_error = detail
                elif self._health_fails < self._health_fail_limit:
                    # Healthy tick: once stable long enough, forget the
                    # failure streak so the next isolated crash backs off
                    # from the bottom of the ladder again.
                    if (
                        self._ready_since is not None
                        and time.monotonic() - self._ready_since >= self._stable_reset_sec
                    ):
                        self._consecutive_failures = 0
                    return
                else:
                    detail = f"/health failed {self._health_fails}× (hung?)"

        if detail is not None:
            # Recovery runs OUTSIDE the lock so its backoff sleep and respawn
            # wait never block stop()/start() callers.
            self._recover(detail)

    def _recover(self, detail: str) -> None:
        # Phase 1 (lock held): clean up the dead child, announce restart.
        with self._lock:
            if self._stop_requested:
                return
            self._terminate_child_locked(detail)
            self.restart_count += 1
            self._health_fails = 0
            self._set_state(STATE_RESTARTING, detail)
            delay = self._backoff[min(self._consecutive_failures, len(self._backoff) - 1)]
            self._consecutive_failures += 1
            self._log.warning("restart #%d in %.2fs: %s", self.restart_count, delay, detail)

        # Phase 2 (lock released): backoff sleep, interruptible by stop().
        deadline = time.monotonic() + delay
        while time.monotonic() < deadline:
            if self._stop_requested:  # GIL-atomic read; stop() sets it lock-free
                return
            time.sleep(min(0.1, max(0.0, deadline - time.monotonic())))

        # Phase 3 (spawn under lock, wait_ready outside lock, commit under lock).
        child: subprocess.Popen[bytes] | None = None
        spawn_ok = True
        with self._lock:
            if self._stop_requested:
                return
            try:
                self._spawn_locked()
                child = self._child
                self._set_state(STATE_STARTING, "respawning after crash")
            except OSError as exc:  # spawn failure (binary gone, …) — keep retrying
                self._last_error = f"respawn failed: {exc}"
                spawn_ok = False
                self._set_state(STATE_RESTARTING, self._last_error)

        ok = self._wait_ready(child, self._health_timeout) if (spawn_ok and child is not None) else False

        with self._lock:
            if self._stop_requested:
                self._terminate_child_locked("stop requested")
                return
            if not ok:
                # Leave no half-alive child behind: terminate it and return to
                # RESTARTING so the next watchdog tick retries with a grown
                # backoff (the ladder caps at its last value).
                self._terminate_child_locked("respawn not ready")
                self._set_state(STATE_RESTARTING, self._last_error or "respawn not ready")
                self._log.error("respawn not ready: %s", self._last_error)
                return
            self._ready_since = time.monotonic()
            self._set_state(STATE_READY, f"recovered after restart #{self.restart_count}")
            self._log.info("server recovered (ready in %.2fs)", self.startup_sec or -1.0)

    # -- internals: state ---------------------------------------------------------

    def _set_state(self, new_state: str, detail: str) -> None:
        old = self._state
        if old == new_state:
            return
        self._state = new_state
        self._log.info("server state: %s → %s (%s)", old, new_state, detail)
        cb = self._on_state_change
        if cb is not None:
            try:
                cb(old, new_state, detail)
            except Exception:  # noqa: BLE001 — a bad callback must not kill the watchdog
                self._log.exception("on_state_change callback raised")


def _last(s: str | None) -> str:
    return s or "?"
