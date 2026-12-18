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
import re
import threading
import time
import uuid
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path
from typing import Any, Callable, Protocol, Sequence

from atcaption_daemon import shared
from atcaption_daemon.audio.gate import EnergyGate, UtteranceSegment
from atcaption_daemon.diaglog import DiagnosticRecorder, default_logs_dir, settings_snapshot_hash
from atcaption_daemon.gdl90 import (
    DEFAULT_GDL90_STALE_SEC,
    DEFAULT_TRAFFIC_RADIUS_NM,
    DEFAULT_TRAFFIC_TTL_SEC,
    Gdl90Source,
    parse_gdl90_addr,
)
from atcaption_daemon.gps import GPS_STALE_SEC, GpsFix, GpsSource, overlay_rebuild_needed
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
    SetFontSize,
    SetHotwordRadius,
    SetLocation,
    SetLogging,
    SetSquelch,
    State,
    Status,
    TranscriptFinal,
    TranscriptPartial,
)
from atcaption_daemon.latency import LatencyCollector, LatencyRow
from atcaption_daemon.pipeline.output import process_final
from atcaption_daemon.pipeline.session_memory import SessionCallsignMemory
from atcaption_daemon.settings import DEFAULT_SQUELCH, Settings, SettingsStore
from atcaption_daemon.stt.server_backend import ServerUnavailable

__all__ = ["DaemonRuntime", "TranscriberBackend", "matches_ownship"]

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

#: A fix older than this is not "active" for ``location_source`` (the feed's
#: own staleness watchdog normally fires first; this is belt-and-braces).
GPS_FIX_FRESH_SEC = 10.0

#: Throttle for GPS fix acquired/lost diagnostic edges (a receiver flapping
#: at the horizon must not spam the UI or the event log).
GPS_EDGE_THROTTLE_SEC = 30.0

#: Sentinel pushed to wake the worker for shutdown.
_STOP = object()


@dataclass(slots=True)
class _Pending:
    """A queued utterance with every timestamp the latency report needs (P2.2).

    ``wall_open`` is the wall clock of the gate-open transition (tracked by
    the capture loop via :attr:`EnergyGate.state` — the gate itself stays
    pure logic, no clock inside). ``t_start`` is stamped by the worker at
    pickup (queue dwell).
    """

    seg: UtteranceSegment
    t_submit: float
    utter_id: str = ""
    utc_start: str = ""
    audio_file: str | None = None
    wall_open: float | None = None
    t_start: float | None = None


class TranscriberBackend(Protocol):
    """What the runtime needs from an STT backend (ServerTranscriber fits)."""

    def transcribe(
        self,
        pcm: bytes,
        *,
        hotwords: Sequence[str] | None = None,
        hotwords_boost: float | None = None,
    ) -> Any: ...


_NATO_WORDS: dict[str, str] = {
    "A": "alpha",
    "B": "bravo",
    "C": "charlie",
    "D": "delta",
    "E": "echo",
    "F": "foxtrot",
    "G": "golf",
    "H": "hotel",
    "I": "india",
    "J": r"juliett?",
    "K": "kilo",
    "L": "lima",
    "M": "mike",
    "N": "november",
    "O": "oscar",
    "P": "papa",
    "Q": "quebec",
    "R": "romeo",
    "S": "sierra",
    "T": "tango",
    "U": "uniform",
    "V": "victor",
    "W": "whiskey",
    "X": r"x-?ray",
    "Y": "yankee",
    "Z": "zulu",
}
_N_NUMBER_RE = re.compile(r"^N([0-9]{1,5})([A-Z]{0,2})$")


@lru_cache(maxsize=64)
def _ownship_patterns(normalized_callsign: str) -> tuple[re.Pattern[str], ...]:
    """Compile literal and spoken NATO-phonetic patterns for an ownship callsign."""
    parts = normalized_callsign.split()
    literal = re.compile(
        r"(?<!\w)" + r"\s+".join(re.escape(p) for p in parts) + r"(?!\w)",
        re.IGNORECASE,
    )
    patterns = [literal]
    m = _N_NUMBER_RE.fullmatch(normalized_callsign)
    if m:
        digits, letters = m.group(1), m.group(2)
        tokens: list[str] = [r"[\s,]*".join(re.escape(d) for d in digits)]
        tokens.extend(_NATO_WORDS[ch] for ch in letters)
        tail_pat = r"[\s,]+".join(tokens)
        patterns.append(re.compile(r"(?<!\w)november[\s,]+" + tail_pat + r"(?!\w)", re.IGNORECASE))
        # Abbreviated callsign (dropped leading "november"): require >=3 chars
        # with letters or >=3 digits so short numbers like "42" don't false-match.
        if (letters and len(digits) + len(letters) >= 3) or len(digits) >= 3:
            patterns.append(re.compile(r"(?<!\w)" + tail_pat + r"(?!\w)", re.IGNORECASE))
            compact_full = f"{digits}{letters}"
            patterns.append(re.compile(r"(?<!\w)" + re.escape(compact_full) + r"(?!\w)", re.IGNORECASE))
        if letters and len(digits) + len(letters) > 3:
            keep = max(1, 3 - len(letters))
            compact_abbrev = f"{digits[-keep:]}{letters}"
            patterns.append(re.compile(r"(?<!\w)" + re.escape(compact_abbrev) + r"(?!\w)", re.IGNORECASE))
    return tuple(patterns)


def matches_ownship(text: str, callsign: str) -> bool:
    """True when ``text`` contains ``callsign`` as a whole token or spoken N-number."""
    cs = " ".join(callsign.split()).upper()
    if not cs or not text:
        return False
    return any(pat.search(text) is not None for pat in _ownship_patterns(cs))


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
        logs_dir: Path | None = None,
        gps: GpsSource | None = None,
        gps_device: str | None = None,
        gdl90: Gdl90Source | None = None,
        gdl90_addr: str | None = None,
        gdl90_traffic_ttl: float = DEFAULT_TRAFFIC_TTL_SEC,
        gdl90_radius_nm: float = DEFAULT_TRAFFIC_RADIUS_NM,
        gdl90_stale_sec: float = DEFAULT_GDL90_STALE_SEC,
        latency: LatencyCollector | None = None,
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
        self._logs_dir_override = logs_dir
        self._gps = gps  # injected (tests/dev); else built from settings in start()
        self._gps_device_override = gps_device
        self._gdl90 = gdl90  # injected (tests/dev); else built from settings in start()
        self._gdl90_addr_override = gdl90_addr
        self._gdl90_traffic_ttl = float(gdl90_traffic_ttl)
        self._gdl90_radius_nm = float(gdl90_radius_nm)
        self._gdl90_stale_sec = float(gdl90_stale_sec)

        self._gate = EnergyGate(threshold=DEFAULT_SQUELCH, **(gate_kwargs or {}))
        self._queue_capacity = max(1, queue_maxsize)
        self._queue: queue.Queue[Any] = queue.Queue(maxsize=self._queue_capacity)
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
        self._rx_detail = ""
        self._dropped_count = 0
        self._last_queue_snapshot: tuple[int, int] | None = None
        self._rx_lock = threading.Lock()
        self._worker_busy = False
        self._settings: Settings = settings_store.current
        self._stream_started = False

        # -- P1.11 diagnostic recorder (toggle-gated, §9) -------------------------
        self._recorder: DiagnosticRecorder | None = None

        # -- P1.13 GPS state (§8; churn rule decided 2026-12-11) -------------------
        self._gps_lock = threading.Lock()
        self._gps_fix: GpsFix | None = None
        self._gps_fix_at = 0.0  # monotonic, last fix emission
        self._gps_had_valid = False
        self._gps_stale = False
        self._gps_drives = False  # latest-wins: manual set_location suppresses GPS
        self._loc_gen = 0  # bumped by manual set_location to race-guard GPS rebuilds
        self._gps_gain_at = 0.0  # throttle for "fix acquired" diagnostics
        self._gps_lost_at = 0.0  # throttle for "fix lost" diagnostics (per direction:
        # a lost right after a gained must still report — flapping is capped
        # per edge, not across edges)
        self._overlay_pos: tuple[float, float] | None = None  # last build position

        # -- P4.5 GDL 90 UDP listener + live traffic state -----------------------
        self._gdl90_lock = threading.Lock()
        self._gdl90_available = False
        self._last_gdl90_broadcast_count = -1
        self._last_gdl90_broadcast_at = 0.0

        # -- P4.12 rolling session callsign memory (fallback when ADS-B offline) ---
        self._session_callsigns = SessionCallsignMemory()

        # -- P2.2 latency collection (opt-in; §11.2/§6.4) ----------------------------
        self._latency = latency
        self._utter_wall_open: float | None = None  # gate-open transition, capture thread
        self._utter_id: str | None = None
        self._utter_utc_start: str | None = None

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

        # §9: diagnostic recording is toggle-gated, default ON.
        if self._settings.logging_enabled:
            self._set_logging_enabled(True)

        # §8/Q3: GPS & GDL 90 are optional — unavailable hardware degrades gracefully.
        self._start_gps()
        self._start_gdl90()

        # §5/§9: device-level diagnostics (clipping, overruns, restarts) fan
        # out through the runtime → UI event + event log.
        self._source.diagnostics_hook = self._on_source_diag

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
        self._record_runtime_event(
            "info",
            f"daemon started (version {self._version or 'unknown'}, source {self._source.describe()})",
            event="daemon_started",
        )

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
        if self._gps is not None:
            try:
                self._gps.close()
            except Exception:  # noqa: BLE001 — shutdown must proceed
                self._log.exception("gps.close raised")
        if self._gdl90 is not None:
            try:
                self._gdl90.close()
            except Exception:  # noqa: BLE001 — shutdown must proceed
                self._log.exception("gdl90.close raised")
        try:
            self._source.close()
        except Exception:  # noqa: BLE001 — shutdown must proceed
            self._log.exception("source.close raised")
        try:
            self._queue.put_nowait(_STOP)
        except queue.Full:
            pass
        for t in (self._capture_thread, self._worker_thread):
            if t is not None and t.is_alive() and t is not threading.current_thread():
                t.join(timeout=grace_sec)
        close_transcriber = getattr(self._transcriber, "close", None)
        if callable(close_transcriber):
            try:
                close_transcriber()
            except Exception:  # noqa: BLE001 — shutdown must proceed
                self._log.exception("transcriber.close raised")
        self._record_runtime_event("info", "daemon stopped", event="daemon_stopped")
        self._stop_recorder()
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
            if (
                exit_on_source_end
                and self._capture_done.is_set()
                and self._queue.unfinished_tasks == 0
                and not self._worker_busy
            ):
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
        if isinstance(command, SetFontSize):
            return self._cmd_set_font_size(command)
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
        # §8 latest-wins: an explicit manual location suppresses GPS-driven
        # overlays until a fix moves ≥ (radius − 5) nm past this position.
        with self._gps_lock:
            self._gps_drives = False
            self._loc_gen += 1
        stack = self._apply_settings_to_stack()
        self._session_callsigns.clear()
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
        # §9: the flag is authoritative either way; recorder start failure
        # degrades to a warn diagnostic (the UI indicator still reflects the
        # persisted flag, and the daemon keeps running).
        self._set_logging_enabled(cmd.enabled)
        return Ack(cmd=cmd.TYPE, ok=True)

    def _cmd_set_font_size(self, cmd: SetFontSize) -> Ack:
        try:
            self._settings = self._store.apply(font_size=cmd.pt)
        except OSError as exc:
            return Ack(cmd=cmd.TYPE, ok=False, error=f"settings write failed: {exc}")
        return Ack(cmd=cmd.TYPE, ok=True)

    # -- state snapshot (get_state / connect push) --------------------------------------

    def build_state(self) -> State:
        with self._rx_lock:
            rx = self._rx
            depth = min(self._queue_capacity, self._queue.qsize())
            dropped = self._dropped_count
        with self._gdl90_lock:
            gdl90_avail = self._gdl90_available
        traffic_count = self._current_gdl90_traffic_count() if gdl90_avail else 0
        stack = self._stacks.current()
        return State(
            rx=rx,
            version=self._version,
            settings=self._settings_wire(self._settings),
            messages=list(self._buffer),
            queue_depth=depth,
            queue_capacity=self._queue_capacity,
            queue_dropped=dropped,
            gdl90_available=gdl90_avail,
            gdl90_traffic_count=traffic_count,
            hotwords={
                "version": stack.version,
                "boost": stack.boost,
                "overlay_id": stack.overlay_id,
                "static_atc": list(stack.static_atc),
                "static_airlines": list(stack.static_airlines),
                "overlay": list(stack.overlay_airports),
                "callsign": stack.callsign,
            },
        )

    def _broadcast_state_snapshot(self) -> None:
        self._emit_event(self.build_state())

    def _settings_wire(self, s: Settings) -> dict[str, Any]:
        """Settings → the ``state.settings`` shape of the contract sample (§10).

        ``location_source`` (§8): ``"gps"`` while a valid, fresh fix drives
        the overlay; ``"manual"`` when the user's location (airport code or
        lat/lon) is what's in effect; ``None`` when neither exists.
        """
        has_loc = s.location_ident is not None or (s.lat is not None and s.lon is not None)
        gps_active = self._gps_fix_active()
        with self._gps_lock:
            fix = self._gps_fix
        if self._gps_drives and gps_active:
            source = "gps"
        elif has_loc:
            source = "manual"
        else:
            source = None
        gps_lat = round(fix.lat, 4) if (gps_active and fix is not None) else None
        gps_lon = round(fix.lon, 4) if (gps_active and fix is not None) else None
        loc_rec = self._stacks.find_airport(s.location_ident) if s.location_ident else None
        return {
            "location": s.location_ident,
            "location_name": loc_rec.name if loc_rec is not None else None,
            "location_source": source,
            "gps_available": gps_active,
            "gps_lat": gps_lat,
            "gps_lon": gps_lon,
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
                    # before the pause is not lost), pause live hardware if
                    # supported so no stale buffer builds up, then wait for resume.
                    self._flush_gate()
                    pause_src = getattr(self._source, "pause", None)
                    if callable(pause_src):
                        try:
                            pause_src()
                        except Exception:  # noqa: BLE001 — pause must still park
                            self._log.exception("source.pause failed")
                    while self._paused.is_set() and not self._stopping.is_set():
                        self._resumed.wait(timeout=0.2)
                    if not self._stopping.is_set():
                        resume_src = getattr(self._source, "resume", None)
                        if callable(resume_src):
                            try:
                                resume_src()
                            except Exception as exc:  # noqa: BLE001 — device error
                                self._log.exception("capture resume failed")
                                self._emit_event(
                                    Diagnostics(level="error", msg=f"capture failed: {exc}")
                                )
                                self._set_rx(RX_ERROR, f"capture failed: {exc}")
                                break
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
                # P2.2: watch the gate-open transition (the gate stays pure
                # logic — no clock inside it); the wall time rides along with
                # the segment all the way to the latency report.
                was_open = self._gate.state == "open"
                segs = self._gate.push(frame)
                for seg in segs:
                    self._submit(
                        seg,
                        self._utter_wall_open,
                        self._utter_id,
                        self._utter_utc_start,
                    )
                    self._utter_wall_open = None
                    self._utter_id = None
                    self._utter_utc_start = None
                if not was_open and self._gate.state == "open":
                    self._utter_wall_open = time.monotonic()
                    self._utter_id = uuid.uuid4().hex
                    lead_sec = (self._gate.min_frames + self._gate.pre_roll_frames) * (
                        self._gate.frame_ms / 1000.0
                    )
                    self._utter_utc_start = utc_now_z(lead_sec)
                    self._emit_event(
                        TranscriptPartial(
                            id=self._utter_id,
                            utc_start=self._utter_utc_start,
                            text="",
                            is_ownship=False,
                        )
                    )
                    if not self._paused.is_set():
                        self._set_rx(RX_TRANSCRIBING)
            # End of stream (or stop): flush a still-open utterance.
            self._flush_gate()
        except Exception:  # noqa: BLE001 — never let the thread die silently
            self._log.exception("capture loop crashed")
        finally:
            self._capture_done.set()

    def _flush_gate(self) -> None:
        seg = self._gate.flush()
        if seg is not None:
            self._submit(
                seg,
                self._utter_wall_open,
                self._utter_id,
                self._utter_utc_start,
            )
            self._utter_wall_open = None
            self._utter_id = None
            self._utter_utc_start = None

    def _submit(
        self,
        seg: UtteranceSegment,
        wall_open: float | None = None,
        utter_id: str | None = None,
        utc_start: str | None = None,
    ) -> None:
        # §9: record the gated utterance BEFORE queueing (the capture thread
        # is the only writer of segments; a recorder failure degrades logging,
        # never capture). The WAV name correlates with the final via the
        # queue item's ``audio_file``.
        utc_start = utc_start or utc_now_z(seg.duration_sec)
        utter_id = utter_id or uuid.uuid4().hex
        audio_file: str | None = None
        rec = self._recorder
        if rec is not None and rec.enabled:
            try:
                audio_file = rec.record_segment(
                    seg.pcm,
                    duration_sec=seg.duration_sec,
                    utc_start=utc_start,
                )
            except Exception:  # noqa: BLE001
                self._log.exception("segment recording failed")
        item = _Pending(
            seg=seg,
            t_submit=time.monotonic(),
            utter_id=utter_id,
            utc_start=utc_start,
            audio_file=audio_file,
            wall_open=wall_open,
        )
        try:
            self._queue.put_nowait(item)
        except queue.Full:
            try:
                self._queue.get_nowait()  # drop the oldest utterance
                self._queue.task_done()
            except queue.Empty:
                pass
            try:
                self._queue.put_nowait(item)
            except queue.Full:
                pass
            with self._rx_lock:
                self._dropped_count += 1
            self._emit_event(
                Diagnostics(
                    level="warn",
                    msg="inference queue full; dropped the oldest utterance",
                )
            )
        self._emit_queue_status()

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
            try:
                if item is _STOP:
                    break
                self._worker_busy = True
                item.t_start = time.monotonic()  # P2.2: queue dwell = t_start − t_submit
                if self._paused.is_set():
                    self._emit_queue_status()
                self._process_segment(item)
            finally:
                self._worker_busy = False
                self._queue.task_done()
        self._worker_busy = False

    def _process_segment(self, p: _Pending) -> None:
        self._worker_busy = True
        if not self._paused.is_set():
            self._set_rx(RX_TRANSCRIBING)
        try:
            # Snapshot per request: a location/radius/callsign change mid-flight
            # applies from the *next* segment, never this one (§8).
            stack = self._stacks.current()
            try:
                result = self._transcriber.transcribe(
                    p.seg.pcm, hotwords=stack.hotwords, hotwords_boost=stack.boost
                )
            except Exception as exc:  # noqa: BLE001 — classified below
                if not self._handle_transcription_error(exc, p, stack):
                    return
            else:
                self._emit_final(p, result, stack=stack)
        finally:
            self._worker_busy = False
            # Badge after the segment: still work queued or capture gate open → transcribing.
            if not self._paused.is_set() and not self._stopping.is_set():
                if not self._queue.empty() or self._gate.state == "open":
                    self._set_rx(RX_TRANSCRIBING)
                elif self.rx == RX_TRANSCRIBING:
                    self._set_rx(RX_LISTENING)

    def _handle_transcription_error(
        self, exc: Exception, p: _Pending, stack: Any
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
                        p.seg.pcm, hotwords=stack.hotwords, hotwords_boost=stack.boost
                    )
                except Exception as retry_exc:  # noqa: BLE001
                    self._fail_segment(retry_exc)
                    return False
                self._emit_final(p, result, stack=stack)
                return True
            self._fail_segment(exc if not recovered else ServerUnavailable("recovery timed out"))
            return False

        self._fail_segment(exc)
        return False

    def _fail_segment(self, exc: Exception) -> None:
        self._log.warning("segment failed: %s", exc)
        self._emit_event(Diagnostics(level="error", msg=f"transcription failed: {exc}"))
        self._set_rx(RX_ERROR, str(exc))

    def _emit_final(self, p: _Pending, result: Any, *, stack: Any) -> None:
        seg = p.seg
        duration = result.audio_duration_sec
        if duration is None:
            duration = seg.duration_sec
        callsign = self._settings.callsign
        pp_mod = shared.postprocess_module()
        ctx = pp_mod.PostProcessContext(
            mode="display",
            active_airport=getattr(stack, "active_airport", None),
            nearby_airports=getattr(stack, "overlay_airports", ()),
            active_runways=getattr(stack, "active_runways", ()),
            active_frequencies=getattr(stack, "active_frequencies", ()),
            active_taxiways=getattr(stack, "active_taxiways", ()),
            callsign=callsign or None,
            nearby_callsigns=self._active_nearby_callsigns(),
            duration_sec=duration,
        )
        proc = process_final(
            result.text,
            duration_sec=duration,
            context=ctx,
            candidates=getattr(result, "candidates", ()),
        )
        self._session_callsigns.observe(proc.text)
        t_final = time.monotonic()
        e2e_ms_exact = max(0.0, (t_final - p.t_submit) * 1000.0)
        latency_ms = int(e2e_ms_exact)
        is_ownship = matches_ownship(proc.text, callsign) if callsign else False
        final = TranscriptFinal(
            id=p.utter_id or uuid.uuid4().hex,
            utc_start=p.utc_start or utc_now_z(seg.duration_sec),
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
        # §9: transcripts.jsonl line for this final (recorder off → no-op).
        rec = self._recorder
        if rec is not None and rec.enabled:
            try:
                rec.record_final(
                    utc_start=final.utc_start,
                    text_final=proc.text,
                    latency_ms=final.latency_ms,
                    model_version=self._version,
                    hotword_overlay_id=getattr(stack, "overlay_id", None),
                    settings_hash=settings_snapshot_hash(self._settings),
                    audio_file=p.audio_file,
                )
            except Exception:  # noqa: BLE001
                self._log.exception("transcript logging failed")
        # P2.2 (§11.2/§6.4): latency row — collector detached → no-op. The
        # "first partial" leg is honestly N/A: server mode has no streaming
        # partials, so the measured legs are gate-open → gate-close → final.
        col = self._latency
        if col is not None:
            try:
                inf = getattr(result, "latency_sec", None)
                inference_ms = float(inf) * 1000 if isinstance(inf, (int, float)) else None
                col.record(
                    LatencyRow(
                        id=final.id,
                        utc_start=final.utc_start,
                        audio_sec=float(duration),
                        gate_ms=(
                            max(0.0, (p.t_submit - p.wall_open) * 1000.0)
                            if p.wall_open is not None
                            else None
                        ),
                        queue_ms=(
                            max(0.0, (p.t_start - p.t_submit) * 1000.0)
                            if p.t_start is not None
                            else None
                        ),
                        inference_ms=inference_ms,
                        e2e_ms=e2e_ms_exact,
                        open_to_final_ms=(
                            max(0.0, (t_final - p.wall_open) * 1000.0)
                            if p.wall_open is not None
                            else None
                        ),
                        decode_x_rt=(duration * 1000 / inference_ms) if inference_ms else None,
                    )
                )
            except Exception:  # noqa: BLE001
                self._log.exception("latency recording failed")
        self._emit_event(final)

    # -- internals: shared --------------------------------------------------------------------

    def _apply_settings_to_stack(self) -> Any:
        """Rebuild the hotword stack from the effective settings; return it.

        Also re-anchors ``_overlay_pos`` (the position the current overlay
        was built from) — the GPS churn rule measures movement from there.
        """
        s = self._settings
        stack = self._stacks.update(
            location=self._effective_location(),
            radius_nm=s.radius_nm,
            callsign=s.callsign or None,
        )
        loc = stack.location
        with self._gps_lock:
            self._overlay_pos = None if loc is None else (round(loc.lat, 4), round(loc.lon, 4))
        return stack

    def _effective_location(self) -> Location | None:
        """§8: a valid, fresh GPS fix drives the overlay — unless the user
        manually overrode it more recently (latest-wins; ``set_location``
        clears ``_gps_drives`` until a fix moves past the churn threshold).
        """
        with self._gps_lock:
            gps_drives = self._gps_drives
        if gps_drives and self._gps_fix_active():
            with self._gps_lock:
                fix = self._gps_fix
            if fix is not None and fix.valid:
                return Location(round(fix.lat, 4), round(fix.lon, 4), "gps")
        return self._location_from_settings()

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

    # -- internals: GPS (P1.13, §8) ----------------------------------------------------------

    def _start_gps(self) -> None:
        """Bring up GPS **only** when a device is configured (Q3: the no-GPS
        path runs byte-identical to before this feature existed)."""
        if self._gps is not None:
            # Injected source (tests / dev rigs): the runtime still owns the
            # callback logic — wiring it here makes a simulated feed drive the
            # *real* fix-handling path.
            self._gps.set_callbacks(
                on_fix=self._on_gps_fix, on_status=self._on_gps_status
            )
            try:
                self._gps.start()
            except Exception as exc:  # noqa: BLE001
                self._emit_event(
                    Diagnostics(level="warn", msg=f"GPS failed to start ({exc}); continuing without GPS")
                )
            return
        device = self._gps_device_override or self._settings.gps_device
        if not device:
            return  # no hardware, no GPS code (§8/Q3)
        baud = self._settings.gps_baud
        try:
            self._gps = GpsSource(
                device=device,
                baud=baud,
                on_fix=self._on_gps_fix,
                on_status=self._on_gps_status,
                logger=self._log,
            )
            self._gps.start()
            self._emit_event(
                Diagnostics(level="info", msg=f"GPS enabled: {device} @ {baud} baud (§8)")
            )
        except Exception as exc:  # noqa: BLE001 — Q3: degrade, never die
            self._gps = None
            self._emit_event(
                Diagnostics(
                    level="warn",
                    msg=f"GPS unavailable ({exc}); continuing without GPS (no-GPS path unchanged)",
                )
            )

    def _active_nearby_callsigns(self) -> tuple[str, ...]:
        """Merge live GDL 90 traffic callsigns with recent session callsigns."""
        gdl90_tails: tuple[str, ...] = ()
        if self._gdl90 is not None:
            with self._gdl90_lock:
                avail = self._gdl90_available
            if avail:
                gdl90_tails = self._gdl90.active_callsigns(
                    ownship_pos=self._effective_ownship_pos(),
                    ownship_callsign=self._settings.callsign or None,
                )
        session_tails = self._session_callsigns.active_tails()
        if not gdl90_tails:
            return session_tails
        if not session_tails:
            return gdl90_tails
        seen = set(gdl90_tails)
        merged = list(gdl90_tails)
        for t in session_tails:
            if t not in seen:
                seen.add(t)
                merged.append(t)
        return tuple(merged)

    def _effective_ownship_pos(self) -> tuple[float, float] | None:
        with self._gps_lock:
            fix = self._gps_fix
        if fix is not None and fix.valid:
            return (fix.lat, fix.lon)
        loc = self._location_from_settings()
        if loc is not None:
            return (loc.lat, loc.lon)
        if self._gdl90 is not None:
            return self._gdl90.ownship_pos
        return None

    def _current_gdl90_traffic_count(self) -> int:
        if self._gdl90 is None:
            return 0
        with self._gdl90_lock:
            if not self._gdl90_available:
                return 0
        return len(
            self._gdl90.active_callsigns(
                ownship_pos=self._effective_ownship_pos(),
                ownship_callsign=self._settings.callsign or None,
            )
        )

    def _start_gdl90(self) -> None:
        if self._gdl90 is not None:
            self._gdl90.set_callbacks(
                on_fix=self._on_gps_fix,
                on_status=self._on_gdl90_status,
                on_traffic=self._on_gdl90_traffic,
            )
            try:
                self._gdl90.start()
            except Exception as exc:  # noqa: BLE001 — P4.5 fail-open
                self._emit_event(
                    Diagnostics(level="warn", msg=f"GDL 90 failed to start ({exc}); continuing without GDL 90")
                )
            return

        if self._gdl90_addr_override is not None:
            try:
                parsed = parse_gdl90_addr(self._gdl90_addr_override)
            except ValueError as exc:
                self._emit_event(
                    Diagnostics(level="warn", msg=f"invalid GDL 90 address ({exc}); GDL 90 disabled")
                )
                return
            if parsed is None:
                return
            host, port = parsed
        else:
            if not self._settings.gdl90_enabled:
                return
            host = self._settings.gdl90_host
            port = self._settings.gdl90_port

        try:
            self._gdl90 = Gdl90Source(
                host=host,
                port=port,
                ttl_sec=self._gdl90_traffic_ttl,
                max_radius_nm=self._gdl90_radius_nm,
                stale_sec=self._gdl90_stale_sec,
                on_fix=self._on_gps_fix,
                on_status=self._on_gdl90_status,
                on_traffic=self._on_gdl90_traffic,
                logger=self._log,
            )
            self._gdl90.start()
            self._emit_event(
                Diagnostics(level="info", msg=f"GDL 90 listening on udp://{host}:{port} (§8)")
            )
        except Exception as exc:  # noqa: BLE001 — P4.5 fail-open
            self._gdl90 = None
            self._emit_event(
                Diagnostics(
                    level="warn",
                    msg=f"GDL 90 unavailable ({exc}); continuing without Stratux feed",
                )
            )

    def _on_gdl90_status(self, status: str) -> None:
        if status == "active":
            with self._gdl90_lock:
                was = self._gdl90_available
                self._gdl90_available = True
            if not was:
                self._emit_event(Diagnostics(level="info", msg="GDL 90 feed active"))
                self._broadcast_state_snapshot()
        elif status == "stale":
            with self._gdl90_lock:
                was = self._gdl90_available
                self._gdl90_available = False
                self._last_gdl90_broadcast_count = 0
            if self._gps is None:
                with self._gps_lock:
                    if self._gps_had_valid:
                        self._gps_stale = True
            if was:
                self._emit_event(
                    Diagnostics(
                        level="warn",
                        msg=(
                            f"GDL 90 feed silent >{self._gdl90_stale_sec:g}s; "
                            "traffic & GDL 90 GPS offline"
                        ),
                    )
                )
                self._broadcast_state_snapshot()

    def _on_gdl90_traffic(self) -> None:
        cnt = self._current_gdl90_traffic_count()
        now = time.monotonic()
        with self._gdl90_lock:
            if not self._gdl90_available:
                return
            prev = self._last_gdl90_broadcast_count
            if cnt == prev:
                return
            edge = (prev <= 0 < cnt) or (cnt == 0 < prev)
            if not edge and (now - self._last_gdl90_broadcast_at) < 2.0:
                return
            self._last_gdl90_broadcast_count = cnt
            self._last_gdl90_broadcast_at = now
        self._broadcast_state_snapshot()

    def _on_gps_fix(self, fix: GpsFix) -> None:
        """GPS reader-thread callback: validity edges + the churn rule.

        Decided 2026-12-11: rebuild the airport overlay **only** when the fix
        moved ≥ (radius − 5) nm since the last build; an inaccurate/invalid
        fix never updates anything (the overlay holds).
        """
        radius = self._settings.radius_nm
        was_active = self._gps_fix_active()
        with self._gps_lock:
            gen = self._loc_gen
            self._gps_fix = fix
            self._gps_fix_at = time.monotonic()
            self._gps_stale = False
            gained = fix.valid and not self._gps_had_valid
            lost = (not fix.valid) and self._gps_had_valid
            self._gps_had_valid = fix.valid
            if fix.valid:
                needed, reason = overlay_rebuild_needed(
                    fix=fix, last_build_pos=self._overlay_pos, radius_nm=radius
                )
                pos = (round(fix.lat, 4), round(fix.lon, 4))
            else:
                needed, reason, pos = False, "", None
            if gained:
                if time.monotonic() - self._gps_gain_at >= GPS_EDGE_THROTTLE_SEC:
                    self._gps_gain_at = time.monotonic()
                else:
                    gained = False
            if lost:
                if time.monotonic() - self._gps_lost_at >= GPS_EDGE_THROTTLE_SEC:
                    self._gps_lost_at = time.monotonic()
                else:
                    lost = False
        now_active = fix.valid

        if gained:
            self._emit_event(
                Diagnostics(
                    level="info",
                    msg=(
                        f"GPS fix acquired ({fix.lat:.4f},{fix.lon:.4f}, "
                        f"quality={fix.quality}, {fix.num_sats} sats)"
                    ),
                )
            )
        if lost:
            self._emit_event(
                Diagnostics(
                    level="info",
                    msg="GPS fix invalid/lost; holding last overlay (no update)",
                )
            )
        if not needed or pos is None:
            if was_active != now_active:
                self._broadcast_state_snapshot()
            return
        # Rebuild from the GPS position (atomic swap — in-flight inference is
        # unaffected, §8); GPS reclaims "drives" from any manual override.
        stack = self._stacks.update(
            location=Location(pos[0], pos[1], "gps"),
            radius_nm=radius,
            callsign=self._settings.callsign or None,
        )
        overridden = False
        with self._gps_lock:
            if self._loc_gen != gen:
                overridden = True
            else:
                self._overlay_pos = pos
                self._gps_drives = True
        if overridden:
            # A manual set_location raced with our stack rebuild; restore it.
            self._apply_settings_to_stack()
            if was_active != now_active:
                self._broadcast_state_snapshot()
            return
        self._emit_event(
            Diagnostics(
                level="info",
                msg=(
                    f"hotword overlay rebuilt from GPS fix: {reason} "
                    f"(overlay {stack.overlay_id}, {stack.layer_counts.get('overlay', 0)} airports)"
                ),
            )
        )
        self._broadcast_state_snapshot()

    def _on_gps_status(self, status: str) -> None:
        if status == "stale":
            was_active = self._gps_fix_active()
            with self._gps_lock:
                had = self._gps_had_valid
                fresh_edge = not self._gps_stale
                self._gps_stale = True
            if had and fresh_edge:
                self._emit_event(
                    Diagnostics(
                        level="info",
                        msg=(
                            f"GPS feed silent >{GPS_STALE_SEC:.0f}s; "
                            "holding last overlay (no update)"
                        ),
                    )
                )
            if was_active or (had and fresh_edge):
                self._broadcast_state_snapshot()
        elif status == "active":
            with self._gps_lock:
                was_stale = self._gps_stale
                self._gps_stale = False
            if was_stale and self._gps_fix_active():
                self._broadcast_state_snapshot()

    def _gps_fix_active(self) -> bool:
        """A valid fix that is neither stale nor aged out (for state/reporting)."""
        with self._gps_lock:
            fix = self._gps_fix
            if fix is None or not fix.valid or self._gps_stale:
                return False
            return (time.monotonic() - self._gps_fix_at) <= GPS_FIX_FRESH_SEC

    # -- internals: diagnostic recording (P1.11, §9) ------------------------------------------

    def _recorder_root(self) -> Path:
        if self._logs_dir_override is not None:
            return Path(self._logs_dir_override)
        if self._settings.logs_dir:
            return Path(self._settings.logs_dir)
        return default_logs_dir()

    def _set_logging_enabled(self, enabled: bool) -> None:
        """Apply the §9 toggle: recorder on/off, indicator event out.

        Order matters: the recorder starts *first* so the "recording ON"
        diagnostic is itself captured in events.jsonl; on start failure the
        warn diagnostic is the whole story (no false "ON" indicator).
        """
        if enabled:
            root = self._recorder_root()
            if self._start_recorder():
                self._emit_event(
                    Diagnostics(level="info", msg=f"diagnostic recording ON → {root} (§9)")
                )
        else:
            self._stop_recorder()
            self._emit_event(Diagnostics(level="info", msg="diagnostic recording OFF"))

    def _start_recorder(self) -> bool:
        rec = self._recorder
        if rec is not None and rec.enabled:
            return True
        candidate = DiagnosticRecorder(self._recorder_root(), logger=self._log)
        try:
            candidate.start()
        except OSError as exc:
            self._emit_event(
                Diagnostics(
                    level="warn",
                    msg=f"diagnostic logging unavailable ({exc}); continuing without it",
                )
            )
            return False
        self._recorder = candidate
        try:
            candidate.record_event(
                "info", f"diagnostic recording started → {candidate.root}",
                event="recording_started",
            )
        except Exception:  # noqa: BLE001
            self._log.exception("recording_started event failed")
        return True

    def _stop_recorder(self) -> None:
        rec, self._recorder = self._recorder, None
        if rec is None:
            return
        try:
            if rec.enabled:
                rec.record_event("info", "diagnostic recording stopped", event="recording_stopped")
        except Exception:  # noqa: BLE001
            self._log.exception("recording_stopped event failed")
        try:
            rec.stop()
        except Exception:  # noqa: BLE001
            self._log.exception("recorder stop failed")

    def _record_runtime_event(self, level: str, msg: str, *, event: str) -> None:
        """§9 event-log line for runtime lifecycle (recorder off → no-op)."""
        rec = self._recorder
        if rec is None or not rec.enabled:
            return
        try:
            rec.record_event(level, msg, event=event)
        except Exception:  # noqa: BLE001
            self._log.exception("runtime event logging failed")

    def _on_source_diag(self, level: str, msg: str) -> None:
        """AudioSource diagnostics hook (§5): device clipping/overruns/restarts
        fan out to the UI and the event log through the same funnel."""
        self._emit_event(Diagnostics(level=level, msg=msg))

    def _set_rx(self, state: str, detail: str = "") -> None:
        with self._rx_lock:
            depth = min(self._queue_capacity, self._queue.qsize())
            dropped = self._dropped_count
            snap = (depth, dropped)
            if self._rx == state and self._rx_detail == detail and self._last_queue_snapshot == snap:
                return
            self._rx = state
            self._rx_detail = detail
            self._last_queue_snapshot = snap
        self._emit_event(
            Status(
                state=state,
                detail=detail,
                queue_depth=depth,
                queue_capacity=self._queue_capacity,
                queue_dropped=dropped,
            )
        )

    def _emit_queue_status(self) -> None:
        with self._rx_lock:
            depth = min(self._queue_capacity, self._queue.qsize())
            dropped = self._dropped_count
            snap = (depth, dropped)
            if self._last_queue_snapshot == snap:
                return
            self._last_queue_snapshot = snap
            state = self._rx
            detail = self._rx_detail
        self._emit_event(
            Status(
                state=state,
                detail=detail,
                queue_depth=depth,
                queue_capacity=self._queue_capacity,
                queue_dropped=dropped,
            )
        )

    def _emit_event(self, frame: Frame) -> None:
        # §9: every diagnostics frame also lands in events.jsonl (recorder
        # off → no-op) and the daemon log (a bare headless daemon has no UI
        # client — console is the only place device warnings can surface).
        if isinstance(frame, Diagnostics):
            level = frame.level if frame.level in ("info", "warn", "error") else "info"
            getattr(self._log, {"info": "info", "warn": "warning", "error": "error"}[level])(
                "diagnostics: %s", frame.msg
            )
            rec = self._recorder
            if rec is not None and rec.enabled:
                try:
                    rec.record_event(frame.level, frame.msg, source="runtime")
                except Exception:  # noqa: BLE001
                    self._log.exception("event logging failed")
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