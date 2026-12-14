"""ALSA live capture source (REQUIREMENTS §5, task P1.12) — the Pi production path.

Mechanism **B3**: an ``arecord`` subprocess (pure stdlib ``subprocess`` +
pipes — ALSA userland is present on Pi OS; no ``sounddevice``/PyAudio
dependency, §12.4)::

    arecord -q -t raw -f S16_LE -r 16000 -c 1 -D <device>

The child writes raw s16le to its stdout; we read it in pipe-sized chunks and
re-emit uniform :data:`FRAME_BYTES` frames. Nothing else in the pipeline
knows the audio came from a sound card — the seam is exactly
:class:`~atcaption_daemon.audio.base.AudioSource`.

**Pause semantics (Q7):** ``pause()`` stops ``arecord`` and discards any
buffered frames; ``resume()`` spawns a fresh ``arecord`` so zero stale audio
or spurious ALSA overrun warnings occur when resuming.

**Continuity & monitoring (§5):**

* Stream end / child death → bounded transparent restarts (a yanked USB card
  or an ALSA hiccup recovers on its own); after ``max_restarts`` consecutive
  quick failures the stream raises :class:`AlsaSourceError` (the runtime
  surfaces ``status: error`` + a diagnostics event).
* Clipping: peak sample ≥ ``clip_peak`` full scale → throttled ``warn``
  diagnostic (§5 "clipping protection flagged in diagnostics").
* ALSA overruns/underruns: the child's stderr is drained on a watcher thread;
  keyword hits become throttled ``warn`` diagnostics.
* Device-open failures (unknown device, busy) raise from ``open()`` with the
  child's stderr in the message — actionable on the Pi.

All device chatter flows through :attr:`~atcaption_daemon.audio.base.AudioSource.diagnostics_hook`
(the runtime fans it out to the UI and the §9 event log).

Pure stdlib (``subprocess``, ``os``, ``array``, ``math``, ``threading``) — §12.4.
"""

from __future__ import annotations

import logging
import math
import subprocess
import sys
import threading
import time
import warnings
from array import array
from collections import deque
from typing import Iterator

try:
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", DeprecationWarning)
        import audioop as _audioop
except ImportError:  # pragma: no cover — Python 3.13+ fallback
    _audioop = None

from atcaption_daemon.audio.base import (
    CHANNELS,
    FRAME_BYTES,
    SAMPLE_RATE,
    SAMPLE_WIDTH,
    AudioSource,
)

__all__ = ["AlsaLiveSource", "AlsaSourceError", "DEFAULT_DEVICE"]

_LOG = logging.getLogger("atcaption_daemon.audio.alsa")

#: ALSA's default device name ("plug:default" of card 0). On a Pi 5 without a
#: capture-capable onboard codec this yields silence — §5 makes the device
#: configurable (``settings.audio_device`` or ``--source alsa:<device>``).
DEFAULT_DEVICE = "default"

#: Bytes to request per ``read1`` (≈ 0.5 s of audio at 16 kHz mono s16le —
#: comfortably above the 64 KiB pipe buffer would over-buffer; this keeps
#: pause latency low and syscall rate trivial).
_CHUNK_BYTES = 16_000

#: stderr keywords that mean "the kernel dropped audio" (§5 dropout logging).
_OVERRUN_KEYWORDS = ("overrun", "underrun")


class AlsaSourceError(RuntimeError):
    """Unrecoverable capture failure (device missing/busy, restarts exhausted)."""


class AlsaLiveSource(AudioSource):
    """Continuous 16 kHz mono s16le capture from an ALSA device via ``arecord``."""

    def __init__(
        self,
        device: str = DEFAULT_DEVICE,
        *,
        arecord_bin: str = "arecord",
        max_restarts: int = 5,
        restart_delay_sec: float = 1.0,
        #: A stream that ran at least this long before dying resets the
        #: consecutive-restart budget (long-lived capture = healthy device).
        healthy_stream_sec: float = 30.0,
        clip_peak: float = 0.99,
        clip_throttle_sec: float = 10.0,
        overrun_throttle_sec: float = 10.0,
        open_probe_sec: float = 0.35,
        logger: logging.Logger | None = None,
    ) -> None:
        self.device = device
        self._arecord_bin = arecord_bin
        self._max_restarts = max(0, int(max_restarts))
        self._restart_delay = max(0.0, float(restart_delay_sec))
        self._healthy_stream_sec = float(healthy_stream_sec)
        self._clip_peak = float(clip_peak)
        self._clip_throttle = float(clip_throttle_sec)
        self._overrun_throttle = float(overrun_throttle_sec)
        self._open_probe = float(open_probe_sec)
        self._log = logger or _LOG

        self._proc: subprocess.Popen[bytes] | None = None
        self._stderr_thread: threading.Thread | None = None
        self._stderr_tail: deque[str] = deque(maxlen=8)  # watcher-retained fallback
        self._closing = False
        self._paused = False
        self._epoch = 0
        self._spawned_at = 0.0
        self._restarts = 0  # consecutive quick failures
        self._buf = bytearray()
        self._buf_off = 0

        # Monitoring state (readable for a future diagnostics screen).
        self.last_peak: int = 0
        self.max_peak: int = 0
        self.clip_count: int = 0
        self.restart_count: int = 0
        self._last_clip_diag = 0.0
        self._last_overrun_diag = 0.0

    # -- lifecycle ----------------------------------------------------------------

    def open(self) -> None:
        """Spawn ``arecord``; raise :class:`AlsaSourceError` if it dies at once."""
        if self._proc is not None and self._proc.poll() is None:
            return  # already open (idempotent)
        self._closing = False
        self._paused = False
        self._spawned_at = time.monotonic()
        self._proc = self._spawn()
        # Catch immediate failures (unknown/busy device) before "ready".
        deadline = time.monotonic() + self._open_probe
        while time.monotonic() < deadline:
            rc = self._proc.poll()
            if rc is not None:
                self._join_stderr_thread()
                err = self._drain_stderr_tail()
                self._close_pipes(self._proc)
                self._proc = None
                raise AlsaSourceError(
                    f"arecord exited immediately (rc={rc}) for device "
                    f"'{self.device}': {err or '(no stderr)'}"
                )
            time.sleep(0.02)
        self._log.info("capture open: arecord on %r", self.device)

    def close(self) -> None:
        """Terminate the child and watcher threads. Idempotent."""
        self._closing = True
        self._epoch += 1
        self._stop_proc()

    def pause(self) -> None:
        """Stop ``arecord`` and discard buffered pre-pause audio (idempotent)."""
        self._paused = True
        self._epoch += 1
        self._stop_proc()

    def resume(self) -> None:
        """Respawn ``arecord`` on a clean stream after ``pause()``."""
        self._paused = False
        if not self._closing:
            self.open()

    def _stop_proc(self) -> None:
        proc, self._proc = self._proc, None
        if proc is not None and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=1.0)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=1.0)
        self._join_stderr_thread()
        self._close_pipes(proc)
        self._buf.clear()
        self._buf_off = 0

    def frames(self) -> Iterator[bytes]:
        """Yield s16le frames; restarts transparently, raises when exhausted."""
        if self._proc is None:
            self.open()
        assert self._proc is not None
        while True:
            avail = len(self._buf) - self._buf_off
            if avail >= FRAME_BYTES:
                # Extract frames under a transient memoryview so no live export
                # can outlive the block (e.g. if close() runs while suspended at yield).
                n_frames = avail // FRAME_BYTES
                with memoryview(self._buf) as mv:
                    frames = [
                        bytes(mv[self._buf_off + i * FRAME_BYTES : self._buf_off + (i + 1) * FRAME_BYTES])
                        for i in range(n_frames)
                    ]
                self._buf_off += n_frames * FRAME_BYTES
                epoch = self._epoch
                for frame in frames:
                    self._monitor_level(frame)
                    yield frame
                    if self._epoch != epoch or self._closing or self._paused:
                        break
            if self._buf_off >= len(self._buf):
                self._buf.clear()
                self._buf_off = 0
            elif self._buf_off >= _CHUNK_BYTES:
                del self._buf[: self._buf_off]
                self._buf_off = 0
            if self._closing or self._paused:
                return
            proc = self._proc
            if proc is None or proc.stdout is None:
                raise AlsaSourceError("capture stream closed unexpectedly")
            try:
                data = proc.stdout.read1(_CHUNK_BYTES)
            except OSError as exc:  # noqa: PERF203 — device-level failure
                if self._closing:
                    return
                raise AlsaSourceError(f"read failed on {self.device}: {exc}") from exc
            if data:
                self._buf += data
                continue
            # EOF: the child exited (or closed stdout). Drain, classify, restart.
            self._buf.clear()
            self._buf_off = 0
            rc = self._reap()
            self._join_stderr_thread()
            err = self._drain_stderr_tail()
            self._close_pipes(self._proc)
            self._proc = None
            if self._closing:
                return
            self._log.warning("arecord stream ended (rc=%s): %s", rc, err or "(no stderr)")
            if not self._may_restart():
                raise AlsaSourceError(
                    f"capture stream on '{self.device}' ended (rc={rc}) and the "
                    f"restart budget is exhausted ({self._max_restarts}): {err or '(no stderr)'}"
                )
            self._restarts += 1
            self.restart_count += 1
            self._diag(
                "warn",
                f"capture stream ended (rc={rc}); restarting arecord "
                f"({self._restarts}/{self._max_restarts})",
            )
            if self._restart_delay:
                time.sleep(self._restart_delay)
            self._spawned_at = time.monotonic()
            self._proc = self._spawn()

    def describe(self) -> str:
        return (
            f"AlsaLiveSource(device={self.device!r}, {SAMPLE_RATE} Hz, "
            f"{CHANNELS} ch, s16le)"
        )

    # -- internals ----------------------------------------------------------------

    def _spawn(self) -> subprocess.Popen[bytes]:
        self._stderr_tail.clear()  # per-child stderr history
        cmd = [
            self._arecord_bin,
            "-q",  # quiet: no informational chatter on stderr
            "-t", "raw",
            "-f", "S16_LE",
            "-r", str(SAMPLE_RATE),
            "-c", str(CHANNELS),
            "-D", self.device,
        ]
        try:
            proc = subprocess.Popen(  # noqa: S603 — fixed argv, no shell
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
        except OSError as exc:
            raise AlsaSourceError(
                f"cannot start {self._arecord_bin!r} for device '{self.device}': {exc}"
            ) from exc
        self._start_stderr_watcher(proc)
        return proc

    def _start_stderr_watcher(self, proc: subprocess.Popen[bytes]) -> None:
        self._join_stderr_thread()
        if proc.stderr is None:
            return

        def drain() -> None:
            fh = proc.stderr
            assert fh is not None
            try:
                while not self._closing and not self._paused:
                    line = fh.readline()
                    if not line:
                        return
                    text = line.decode("utf-8", "replace").strip()
                    if text:
                        # Retained so the EOF/open-failure paths can quote the
                        # child even if the watcher already consumed the pipe.
                        self._stderr_tail.append(text[:160])
                    self._maybe_overrun_diag(line)
            except (OSError, ValueError):
                return  # closed under us — fine at teardown

        t = threading.Thread(target=drain, name="alsa-stderr", daemon=True)
        t.start()
        self._stderr_thread = t

    def _join_stderr_thread(self) -> None:
        t, self._stderr_thread = self._stderr_thread, None
        if t is not None and t.is_alive() and t is not threading.current_thread():
            t.join(timeout=0.5)

    @staticmethod
    def _close_pipes(proc: subprocess.Popen[bytes] | None) -> None:
        if proc is None:
            return
        for pipe in (proc.stdout, proc.stderr):
            if pipe is not None:
                try:
                    pipe.close()
                except OSError:
                    pass

    def _reap(self) -> int | None:
        """Wait briefly for the exited child; return its rc (None if weird)."""
        proc = self._proc
        if proc is None:
            return None
        try:
            return proc.wait(timeout=0.5)
        except subprocess.TimeoutExpired:
            # EOF on stdout but alive: shouldn't happen; terminate and move on.
            proc.terminate()
            try:
                return proc.wait(timeout=1.0)
            except subprocess.TimeoutExpired:
                proc.kill()
                return None

    def _drain_stderr_tail(self, limit: int = 512) -> str:
        """The child's stderr for error messages: pipe first, watcher-retained
        lines as fallback (the watcher may already have consumed the pipe)."""
        text = ""
        proc = self._proc
        if proc is not None and proc.stderr is not None:
            try:
                text = proc.stderr.read().decode("utf-8", "replace")
            except (OSError, ValueError):
                text = ""
        if not text.strip():
            text = "\n".join(self._stderr_tail)
        text = text.strip()
        return text[-limit:]

    @property
    def _proc_rc(self) -> int | None:
        proc = self._proc
        return proc.returncode if proc is not None else None

    def _may_restart(self) -> bool:
        ran = time.monotonic() - self._spawned_at
        if ran >= self._healthy_stream_sec:
            self._restarts = 0  # long-lived stream → budget resets
        return self._restarts < self._max_restarts

    def _monitor_level(self, data: bytes) -> None:
        """Peak-sample clipping monitor (§5). Native-order int16 view; all
        supported platforms (ARM/x86, Linux/macOS) are little-endian, and a
        big-endian host would byteswap rather than misread."""
        n = len(data) - (len(data) % 2)
        if n <= 0:
            return
        if _audioop is not None and sys.byteorder == "little":
            peak = _audioop.max(data[:n], 2)
        else:
            samples = array("h")
            samples.frombytes(data[:n])
            if sys.byteorder == "big":  # pragma: no cover — targets are LE
                samples.byteswap()
            peak = max(map(abs, samples))
        self.last_peak = peak
        if peak > self.max_peak:
            self.max_peak = peak
        threshold = self._clip_peak * 32_767
        if peak >= threshold:
            self.clip_count += 1
            now = time.monotonic()
            if now - self._last_clip_diag >= self._clip_throttle:
                self._last_clip_diag = now
                dbfs = 20 * math.log10(max(peak, 1) / 32_767)
                self._diag(
                    "warn",
                    f"input clipping on '{self.device}' (peak {dbfs:+.1f} dBFS, "
                    f"count {self.clip_count}) — check intercom/tap gain (§5)",
                )

    def _maybe_overrun_diag(self, line: bytes) -> None:
        text = line.decode("utf-8", "replace").strip()
        low = text.lower()
        if not any(k in low for k in _OVERRUN_KEYWORDS):
            return
        now = time.monotonic()
        if now - self._last_overrun_diag < self._overrun_throttle:
            return
        self._last_overrun_diag = now
        self._diag("warn", f"ALSA device '{self.device}': {text} (audio dropped)")
