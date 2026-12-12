"""Daemon runtime: capture → gate → STT → output → IPC, with pause/resume.

The orchestration core (tasks P1.9 + P1.10). Everything built in P1.1–P1.8
plugs in here:

* an :class:`~atcaption_daemon.audio.base.AudioSource` (file replay in dev,
  ALSA on the Pi — P1.12),
* the :class:`~atcaption_daemon.audio.gate.EnergyGate` (squelch from
  settings, adjustable at runtime via ``set_squelch``),
* a server-mode transcriber (anything with ``transcribe(pcm, hotwords=…,
  hotwords_boost=…)`` — :class:`~atcaption_daemon.stt.ServerTranscriber` in
  production), supervised by
  :class:`~atcaption_daemon.stt.supervisor.CrispAsrServerSupervisor`,
* the :class:`~atcaption_daemon.hotwords.stack.HotwordStackManager` (snapshot
  per request; rebuilds never interrupt in-flight inference, §8),
* the §6.5 output pipeline (:func:`~atcaption_daemon.pipeline.output.process_final`),
* the :class:`~atcaption_daemon.settings.SettingsStore` (B1 unified store),
* an :class:`~atcaption_daemon.ipc.server.IpcServer` (events out, commands in).

Threads: a **capture thread** (pulls frames, runs the gate, submits finished
utterances) and one **inference worker** (drains a bounded queue, snapshots
the hotword stack per request, transcribes, guards+normalizes, emits
``transcript.final`` and appends to the B8 message buffer). The IPC server
runs its own threads; command handlers execute on a client reader thread and
touch only thread-safe collaborators (settings store, stack manager, gate's
``set_threshold``, pause events).

**Pause semantics (Q7 + B7, P1.10):**

* ``pause()`` flips the RX badge to ``paused`` immediately and tells the
  capture thread to stop pulling frames (for ``AlsaLiveSource`` that halts
  capture — the ``arecord`` child blocks on a full pipe, §7.3).
* An open utterance at pause time is **flushed and transcribed**: audio
  captured before the pause is not lost (B7). New audio during the pause is
  not captured (Q7: "transmissions during pause are lost").
* An in-flight ``/inference`` request **finishes** (B7) — its final still
  reaches the UI — and any already-queued segments drain; the worker then
  parks. ``resume()`` wakes capture (and the worker) and restores the badge.

**Recovery:** on :class:`~atcaption_daemon.stt.server_backend.ServerUnavailable`
the runtime calls ``on_server_down()`` (wired to supervisor ``poke()`` +
``wait_ready(since_pid=…)`` in production) and retries the segment once.
Hard failures (HTTP errors, timeouts, failed recovery) surface as
``status: error`` + a ``diagnostics`` event; the next successful segment
clears the badge.

Pure stdlib (``threading``, ``queue``, ``time``, ``uuid``) — §12.4.
"""

from __future__ import annotations

import logging
import queue
import threading
import time
import uuid
from collections import deque
from datetime import datetime, timezone
from typing import Any, Callable, Protocol, Sequence

from atcaption_daemon.audio.gate import EnergyGate, UtteranceSegment
from atcaption_daemon.hotwords.stack import HotwordStackManager, Location, sanitize_callsign
from atcaption_daemon.ipc.contract import (
    Ack,
    Command,
    Diagnostics,
    Frame,
    GetState,
    Pause,
    Resume,
    SetCallsign,
    SetHotwordRadius,
    SetLocation,
    SetLogging,
    SetSquelch,
    State,
    Status,
    TranscriptFinal,
)
from atcaption_daemon.pipeline.output import process_final
from atcaption_daemon.settings import Settings, SettingsStore
from atcaption_daemon.stt.server_backend import ServerUnavailable

__all__ = ["DaemonRuntime", "TranscriberBackend"]

_LOG = logging.getLogger("atcaption_daemon.runtime")

#: B8 — recent-message buffer size for ``get_state`` snapshots.
MESSAGE_BUFFER_N = 50

#: In-flight segment queue depth; overflow drops the oldest utterance
#: (bounded memory; a Pi that can't keep up degrades, never dies).
DEFAULT_QUEUE_MAXSIZE = 8

#: RX badge values (contract ``status.state`` / ``state.rx``).
RX_LISTENING = "listening"
RX_TRANSCRIBING = "transcribing"
RX_PAUSED = "paused"
RX_ERROR = "error"

#: Sentinel pushed to wake the worker for shutdown.
_STOP = object()


class TranscriberBackend(Protocol):
    """What the runtime needs from an STT backend (ServerTranscriber fits)."""

    def transcribe(
        self,
        pcm: bytes,
        *,
        hotwords: Sequence[str] | None = None,
        hotwords_boost: float | None = None,
    ) -> Any: ...


def utc_now_z(seconds_offset: float = 0.0) -> str:
    """ISO-8601 UTC with ``Z`` (contract convention), optionally in the past."""
    dt = datetime.fromtimestamp(time.time() - seconds_offset, tz=timezone.utc)
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


class DaemonRuntime:
    """Wires the P1 modules into a running daemon (P1.9 + P1.10)."""

    def __init__(
        self,
        *,
        source: Any,
        transcriber: TranscriberBackend,
        settings_store: SettingsStore,
        stack_manager: HotwordStackManager,
        version: str = "",
        on_server_down: Callable[[], bool] | None = None,
        ipc: Any = None,
        emit: Callable[[Frame], None] | None = None,
        buffer_n: int = MESSAGE_BUFFER_N,
        queue_maxsize: int = DEFAULT_QUEUE_MAXSIZE,
        gate_kwargs: dict[str, Any] | None = None,
        logger: logging.Logger | None = None,
    ) -> None:
        self._source = source
        self._transcriber = transcriber
        self._store = settings_store
        self._stacks = stack_manager
        self._version = version
        self._on_server_down = on_server_down
        self._ipc = ipc
        self._emit = emit
        self._log = logger or _LOG

        self._gate = EnergyGate(threshold=0.02, **(gate_kwargs or {}))
        self._queue: queue.Queue[Any] = queue.Queue(maxsize=max(1, queue_maxsize))
        self._buffer: deque[dict[str, Any]] = deque(maxlen=max(1, buffer_n))

        self._paused = threading.Event()
        self._resumed = threading.Event()
        self._resumed.set()  # not paused initially
        self._stopping = threading.Event()
        self._capture_done = threading.Event()
        self._capture_thread: threading.Thread | None = None
        self._worker_thread: threading.Thread | None = None
        self._started = False
        self._stopped = False

        self._rx = RX_LISTENING
        self._rx_lock = threading.Lock()
        self._worker_busy = False
        self._settings: Settings = settings_store.current
        self._stream_started = False

    # -- lifecycle -----------------------------------------------------------------

    @property
    def rx(self) -> str:
        with self._rx_lock:
            return self._rx

    @property
    def gate(self) -> EnergyGate:
        """The energy gate (squelch adjustments are observable here)."""
        return self._gate

    @property
    def paused(self) -> bool:
        return self._paused.is_set()

    @property
    def settings(self) -> Settings:
        return self._settings

    @property
    def buffer(self) -> list[dict[str, Any]]:
        """Recent ``transcript.final`` payloads, oldest first (B8)."""
        return list(self._buffer)

    def attach_ipc(self, ipc: Any) -> None:
        """Late-bind the IPC server (breaks the runtime↔server construction cycle)."""
        self._ipc = ipc

    def start(self) -> None:
        """Load settings, open the source, start capture + worker threads."""
        if self._started:
            return
        self._started = True

        self._settings = self._store.load()
        if self._store.corrupt:
            self._emit_event(
                Diagnostics(
                    level="warn",
                    msg=f"settings file was corrupt, using defaults: {self._store.last_load_error}",
                )
            )
        self._gate.set_threshold(self._settings.squelch)
        self._apply_settings_to_stack()

        self._source.open()
        self._capture_thread = threading.Thread(
            target=self._capture_loop, name="capture", daemon=True
        )
        self._worker_thread = threading.Thread(
            target=self._worker_loop, name="inference", daemon=True
        )
        self._capture_thread.start()
        self._worker_thread.start()
        self._set_rx(RX_LISTENING, self._source.describe())
        self._log.info("runtime started (source: %s)", self._source.describe())

    def stop(self, grace_sec: float = 5.0) -> None:
        """Stop capture + worker; close the source. Idempotent.

        In-flight inference gets up to ``grace_sec`` to finish (the worker is
        joined); the STT supervisor itself is owned by the caller and is
        stopped separately (after the runtime, so finals can still land).
        """
        if self._stopped:
            return
        self._stopped = True
        self._stopping.set()
        self._paused.clear()
        self._resumed.set()  # wake anyone parked
        try:
            self._source.close()
        except Exception:  # noqa: BLE001 — shutdown must proceed
            self._log.exception("source.close raised")
        for t in (self._capture_thread, self._worker_thread):
            if t is not None and t.is_alive() and t is not threading.current_thread():
                t.join(timeout=grace_sec)
        self._log.info("runtime stopped")

    def wait(
        self,
        stop_event: threading.Event | None = None,
        *,
        exit_on_source_end: bool = False,
        poll: float = 0.05,
    ) -> None:
        """Block until ``stop_event`` fires, or (optionally) the source ended
        and the queue drained — the file-replay one-shot mode."""
        while not self._stopping.is_set():
            if stop_event is not None and stop_event.is_set():
                return
            if exit_on_source_end and self._capture_done.is_set() and self._queue.empty():
                # Give the worker a moment to drain the final segments.
                time.sleep(0.1)
                if self._queue.empty() and not self._worker_busy:
                    return
            time.sleep(poll)

    # -- pause / resume (P1.10, Q7 + B7) ---------------------------------------------

    def pause(self) -> None:
        """Pause-everything: stop capture; in-flight request finishes (B7).

        The badge flips immediately. The capture thread flushes any open
        utterance (audio captured before the pause is not lost) and parks;
        the worker drains already-queued segments, then parks.
        """
        if not self._started or self._stopping.is_set():
            return
        self._paused.set()
        self._resumed.clear()
        self._set_rx(RX_PAUSED)
        self._log.info("paused")

    def resume(self) -> None:
        """Restore capture; the badge returns to listening/transcribing."""
        if not self._started or self._stopping.is_set():
            return
        self._paused.clear()
        self._resumed.set()
        self._set_rx(RX_TRANSCRIBING if not self._queue.empty() else RX_LISTENING)
        self._log.info("resumed")

    # -- commands (P1.9: every contract command except get_state) ----------------------

    def handle_command(self, client: Any, command: Command) -> Frame | None:
        """Apply one command; return the reply frame (``Ack``, or ``State``).

        Runs on the IPC client's reader thread. ``get_state`` never arrives
        here (the server answers it from :meth:`build_state`), but direct
        callers get the state frame for convenience.
        """
        if isinstance(command, SetLocation):
            return self._cmd_set_location(client, command)
        if isinstance(command, SetHotwordRadius):
            return self._cmd_set_radius(command)
        if isinstance(command, SetSquelch):
            return self._cmd_set_squelch(command)
        if isinstance(command, SetCallsign):
            return self._cmd_set_callsign(command)
        if isinstance(command, SetLogging):
            return self._cmd_set_logging(command)
        if isinstance(command, Pause):
            self.pause()
            return Ack(cmd=command.TYPE, ok=True)
        if isinstance(command, Resume):
            self.resume()
            return Ack(cmd=command.TYPE, ok=True)
        if isinstance(command, GetState):
            return self.build_state()
        return Ack(cmd=command.TYPE, ok=False, error=f"unsupported command '{command.TYPE}'")

    def _cmd_set_location(self, client: Any, cmd: SetLocation) -> Ack:
        ident: str | None = None
        if cmd.ident is not None:
            rec = self._stacks.find_airport(cmd.ident)
            if rec is None:
                return Ack(
                    cmd=cmd.TYPE,
                    ok=False,
                    error=f"airport ident '{cmd.ident.strip().upper()}' not found in index",
                )
            ident = rec.ident.strip().upper()
            lat, lon = rec.lat, rec.lon
        else:
            lat, lon = cmd.lat, cmd.lon  # contract decoder already range-checked
        try:
            self._settings = self._store.apply(
                location_ident=ident, lat=lat, lon=lon
            )
        except OSError as exc:
            return Ack(cmd=cmd.TYPE, ok=False, error=f"settings write failed: {exc}")
        stack = self._apply_settings_to_stack()
        where = ident if ident else f"{lat:.4f},{lon:.4f}"
        self._emit_event(
            Diagnostics(
                level="info",
                msg=(
                    f"hotword overlay rebuilt: {stack.layer_counts.get('overlay', 0)} "
                    f"airports within {stack.radius_nm:g} nm of {where} "
                    f"(overlay {stack.overlay_id})"
                ),
            )
        )
        return Ack(cmd=cmd.TYPE, ok=True)

    def _cmd_set_radius(self, cmd: SetHotwordRadius) -> Ack:
        try:
            self._settings = self._store.apply(radius_nm=cmd.nm)
        except OSError as exc:
            return Ack(cmd=cmd.TYPE, ok=False, error=f"settings write failed: {exc}")
        self._apply_settings_to_stack()
        return Ack(cmd=cmd.TYPE, ok=True)

    def _cmd_set_squelch(self, cmd: SetSquelch) -> Ack:
        try:
            self._settings = self._store.apply(squelch=cmd.threshold)
        except OSError as exc:
            return Ack(cmd=cmd.TYPE, ok=False, error=f"settings write failed: {exc}")
        # The store clamped/sanitized the value — push the *effective* one.
        self._gate.set_threshold(self._settings.squelch)
        return Ack(cmd=cmd.TYPE, ok=True)

    def _cmd_set_callsign(self, cmd: SetCallsign) -> Ack:
        cleaned = sanitize_callsign(cmd.tail)
        if cleaned is None:
            return Ack(
                cmd=cmd.TYPE,
                ok=False,
                error=(
                    f"invalid callsign '{cmd.tail}' "
                    "(1–16 chars: A–Z, 0–9, dash, space)"
                ),
            )
        try:
            self._settings = self._store.apply(callsign=cleaned)
        except OSError as exc:
            return Ack(cmd=cmd.TYPE, ok=False, error=f"settings write failed: {exc}")
        self._apply_settings_to_stack()
        return Ack(cmd=cmd.TYPE, ok=True)

    def _cmd_set_logging(self, cmd: SetLogging) -> Ack:
        try:
            self._settings = self._store.apply(logging_enabled=cmd.enabled)
        except OSError as exc:
            return Ack(cmd=cmd.TYPE, ok=False, error=f"settings write failed: {exc}")
        # The gated JSONL/WAV logger itself lands with P1.11; the flag and
        # its persistence are authoritative now.
        return Ack(cmd=cmd.TYPE, ok=True)

    # -- state snapshot (get_state / connect push) --------------------------------------

    def build_state(self) -> State:
        return State(
            rx=self.rx,
            version=self._version,
            settings=self._settings_wire(self._settings),
            messages=list(self._buffer),
        )

    @staticmethod
    def _settings_wire(s: Settings) -> dict[str, Any]:
        """Settings → the ``state.settings`` shape of the contract sample (§10)."""
        has_loc = s.location_ident is not None or (s.lat is not None and s.lon is not None)
        return {
            "location": s.location_ident,
            "location_source": "manual" if has_loc else None,
            "radius_nm": s.radius_nm,
            "callsign": s.callsign or None,
            "squelch": s.squelch,
            "logging": s.logging_enabled,
            "audio_device": s.audio_device,
            "font_size_pt": s.font_size,
        }

    # -- internals: capture thread ---------------------------------------------------------

    def _capture_loop(self) -> None:
        try:
            frames = self._source.frames()
            while not self._stopping.is_set():
                if self._paused.is_set():
                    # Park: flush any open utterance first (B7 — audio captured
                    # before the pause is not lost), then wait for resume.
                    self._flush_gate()
                    while self._paused.is_set() and not self._stopping.is_set():
                        self._resumed.wait(timeout=0.2)
                    continue
                try:
                    frame = next(frames)
                except StopIteration:
                    break
                except Exception as exc:  # noqa: BLE001 — device error
                    self._log.exception("capture failed")
                    self._emit_event(
                        Diagnostics(level="error", msg=f"capture failed: {exc}")
                    )
                    self._set_rx(RX_ERROR, f"capture failed: {exc}")
                    break
                if not self._stream_started:
                    self._stream_started = True
                for seg in self._gate.push(frame):
                    self._submit(seg)
            # End of stream (or stop): flush a still-open utterance.
            self._flush_gate()
        except Exception:  # noqa: BLE001 — never let the thread die silently
            self._log.exception("capture loop crashed")
        finally:
            self._capture_done.set()

    def _flush_gate(self) -> None:
        seg = self._gate.flush()
        if seg is not None:
            self._submit(seg)

    def _submit(self, seg: UtteranceSegment) -> None:
        item = (seg, time.time())
        try:
            self._queue.put_nowait(item)
        except queue.Full:
            try:
                self._queue.get_nowait()  # drop the oldest utterance
            except queue.Empty:
                pass
            try:
                self._queue.put_nowait(item)
            except queue.Full:
                pass
            self._emit_event(
                Diagnostics(
                    level="warn",
                    msg="inference queue full; dropped the oldest utterance",
                )
            )

    # -- internals: inference worker ---------------------------------------------------------

    def _worker_loop(self) -> None:
        while not self._stopping.is_set():
            try:
                item = self._queue.get(timeout=0.2)
            except queue.Empty:
                if self._paused.is_set():
                    # Queue drained during a pause: park until resume.
                    while self._paused.is_set() and not self._stopping.is_set():
                        self._resumed.wait(timeout=0.2)
                continue
            if item is _STOP:
                break
            self._process_segment(*item)
        self._worker_busy = False

    def _process_segment(self, seg: UtteranceSegment, t_submit: float) -> None:
        self._worker_busy = True
        if not self._paused.is_set():
            self._set_rx(RX_TRANSCRIBING)
        try:
            # Snapshot per request: a location/radius/callsign change mid-flight
            # applies from the *next* segment, never this one (§8).
            stack = self._stacks.current()
            try:
                result = self._transcriber.transcribe(
                    seg.pcm, hotwords=stack.hotwords, hotwords_boost=stack.boost
                )
            except Exception as exc:  # noqa: BLE001 — classified below
                if not self._handle_transcription_error(exc, seg, stack, t_submit):
                    return
            else:
                self._emit_final(seg, result, t_submit)
        finally:
            self._worker_busy = False
            # Badge after the segment: still work queued → transcribing.
            if not self._paused.is_set() and not self._stopping.is_set():
                if not self._queue.empty():
                    self._set_rx(RX_TRANSCRIBING)
                elif self.rx == RX_TRANSCRIBING:
                    self._set_rx(RX_LISTENING)

    def _handle_transcription_error(
        self, exc: Exception, seg: UtteranceSegment, stack: Any, t_submit: float
    ) -> bool:
        """Classify a transcribe failure. True → the segment was retried and
        succeeded (the retry path already emitted the final)."""
        if isinstance(exc, ServerUnavailable) and self._on_server_down is not None:
            self._emit_event(
                Diagnostics(level="warn", msg=f"STT server unavailable ({exc}); recovering…")
            )
            recovered = False
            try:
                recovered = bool(self._on_server_down())
            except Exception:  # noqa: BLE001
                self._log.exception("on_server_down hook raised")
            if recovered and not self._stopping.is_set():
                try:
                    result = self._transcriber.transcribe(
                        seg.pcm, hotwords=stack.hotwords, hotwords_boost=stack.boost
                    )
                except Exception as retry_exc:  # noqa: BLE001
                    self._fail_segment(retry_exc)
                    return False
                self._emit_final(seg, result, t_submit)
                return True
            self._fail_segment(exc if not recovered else ServerUnavailable("recovery timed out"))
            return False

        self._fail_segment(exc)
        return False

    def _fail_segment(self, exc: Exception) -> None:
        self._log.warning("segment failed: %s", exc)
        self._emit_event(Diagnostics(level="error", msg=f"transcription failed: {exc}"))
        self._set_rx(RX_ERROR, str(exc))

    def _emit_final(
        self, seg: UtteranceSegment, result: Any, t_submit: float
    ) -> None:
        duration = result.audio_duration_sec
        if duration is None:
            duration = seg.duration_sec
        proc = process_final(result.text, duration_sec=duration)
        latency_ms = max(0, int((time.time() - t_submit) * 1000))
        callsign = self._settings.callsign
        is_ownship = bool(callsign) and callsign.casefold() in proc.text.casefold()
        final = TranscriptFinal(
            id=uuid.uuid4().hex,
            utc_start=utc_now_z(seg.duration_sec),
            text=proc.text,
            is_ownship=is_ownship,
            latency_ms=latency_ms,
        )
        self._buffer.append(
            {
                "id": final.id,
                "utc_start": final.utc_start,
                "text": final.text,
                "is_ownship": final.is_ownship,
                "latency_ms": final.latency_ms,
            }
        )
        if proc.truncated:
            self._emit_event(
                Diagnostics(level="warn", msg="transcript truncated by degeneration guard")
            )
        self._emit_event(final)

    # -- internals: shared --------------------------------------------------------------------

    def _apply_settings_to_stack(self) -> Any:
        """Rebuild the hotword stack from the current settings; return it."""
        s = self._settings
        return self._stacks.update(
            location=self._location_from_settings(),
            radius_nm=s.radius_nm,
            callsign=s.callsign or None,
        )

    def _location_from_settings(self) -> Location | None:
        """The persisted location as a :class:`Location`, or None.

        An ident prefers its airport-index centroid (the index is the source
        of truth); explicit lat/lon are the fallback (and the lat/lon-only
        form). An ident missing from the index with no coords yields None —
        no overlay rather than a bogus (0, 0) one.
        """
        s = self._settings
        if s.location_ident is not None:
            rec = self._stacks.find_airport(s.location_ident)
            if rec is not None:
                return Location(rec.lat, rec.lon, "manual", rec.ident.strip().upper())
            if s.lat is not None and s.lon is not None:
                return Location(s.lat, s.lon, "manual", s.location_ident)
            return None
        if s.lat is not None and s.lon is not None:
            return Location(s.lat, s.lon, "manual", None)
        return None

    def _set_rx(self, state: str, detail: str = "") -> None:
        with self._rx_lock:
            if self._rx == state:
                return
            self._rx = state
        self._emit_event(Status(state=state, detail=detail))

    def _emit_event(self, frame: Frame) -> None:
        if self._ipc is not None:
            try:
                self._ipc.broadcast(frame)
            except Exception:  # noqa: BLE001 — a dead UI must not kill the daemon
                self._log.exception("IPC broadcast failed")
        if self._emit is not None:
            try:
                self._emit(frame)
            except Exception:  # noqa: BLE001
                self._log.exception("event sink raised")