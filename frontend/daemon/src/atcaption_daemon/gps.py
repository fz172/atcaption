"""GPS location source (REQUIREMENTS §8, task P1.13) — NMEA GGA/RMC over UART.

**Software-ready (Q3):** the no-GPS path must work fully unchanged — this
module is only instantiated when a device is configured (``settings.gps_device``
or ``--gps-device``), and every failure mode (missing device node, garbage
sentences, silence) degrades to "no fixes", never to a crash.

Parsing: checksum-verified ``$…GGA`` / ``$…RMC`` sentences (any talker: GP,
GN, GL, …). A fix is *authoritative* only when it is **accurate** (§8):

* GGA fix quality ≥ 1 (0 = no fix),
* RMC status ``A`` when an RMC has been seen (``V`` vetoes — contradictory
  sentences mean "can't get an accurate location"),
* sane, finite, non-null-island coordinates.

**Overlay churn rule (decided 2026-12-11):** the airport-hotword overlay is
rebuilt from GPS **only when the position moved at least
``radius_nm − 5`` nautical miles** since the last build (radius clamps to
20–100 nm → threshold 15–95 nm; the 1 nm floor is belt-and-braces). No valid
fix → no rebuild, ever: the overlay simply holds (last GPS build or the
manual location). Explicit commands (``set_location``/``set_radius``/
``set_callsign``) always apply immediately — the rule only tames the 1 Hz
fix firehose. :func:`gps_rebuild_threshold_nm` and
:func:`overlay_rebuild_needed` are pure functions so the rule is unit-tested
in isolation; the runtime wires them in.

Feeds: :class:`SerialNmeaFeed` (production — ``os.open`` + ``termios``/
``tty`` raw mode, pure stdlib, no pyserial per §12.4) with a silence
watchdog **and USB hot-replug resilience (P4.10):** a read error means the
device node vanished (unplug); the reader thread flags the feed stale and
reopens with exponential backoff until the GPS reappears — no daemon
restart needed. Plus :class:`ListNmeaFeed` / :class:`FileNmeaFeed` for the
simulated-fix tests and dev replays (pump-driven, no threads).

Pure stdlib (``os``, ``termios``, ``tty``, ``select``, ``math``,
``threading``) — §12.4.
"""

from __future__ import annotations

import logging
import math
import os
import select
import threading
import time
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterator, Sequence

__all__ = [
    "EARTH_RADIUS_NM",
    "GGA",
    "GpsError",
    "GpsFix",
    "GpsSource",
    "RMC",
    "FileNmeaFeed",
    "ListNmeaFeed",
    "SerialNmeaFeed",
    "gps_rebuild_threshold_nm",
    "haversine_nm",
    "overlay_rebuild_needed",
    "parse_gga",
    "parse_rmc",
    "parse_sentence",
    "verify_checksum",
]

_LOG = logging.getLogger("atcaption_daemon.gps")

#: Mean Earth radius in nautical miles (1 arcmin ≈ 1 nm).
EARTH_RADIUS_NM = 3440.065

#: §8/P1.13 churn rule: rebuild only after moving ``radius − margin`` nm.
GPS_MARGIN_NM = 5.0
#: Floor for degenerate radii (the settings clamp keeps radius ≥ 20 nm, so
#: the floor never binds in production — it keeps the pure function safe).
GPS_REBUILD_FLOOR_NM = 1.0

#: Feed silence that means "the receiver is gone" (fixes are ~1 Hz).
GPS_STALE_SEC = 10.0

#: Cap for unterminated NMEA line buffering (protects against misconfigured baud).
_MAX_NMEA_BUF_BYTES = 4096

#: USB GPS reconnect backoff (P4.10): first retry delay, doubling cap. The
#: wait runs on the stop event, so ``close()`` always interrupts it.
_RECONNECT_BACKOFF_START_SEC = 0.5
_RECONNECT_BACKOFF_MAX_SEC = 8.0

GGA = "GGA"
RMC = "RMC"


class GpsError(RuntimeError):
    """Unrecoverable GPS source failure (bad baud, missing device)."""


# ---------------------------------------------------------------------------
# sentence parsing
# ---------------------------------------------------------------------------


def verify_checksum(body: str, checksum: str) -> bool:
    """XOR of the bytes between ``$``/``!`` and ``*`` must equal ``*HH``."""
    if len(checksum) != 2:
        return False
    try:
        expect = int(checksum, 16)
    except ValueError:
        return False
    calc = 0
    for byte in body.encode("utf-8", "replace"):
        calc ^= byte
    return calc == expect


def _split_sentence(line: str) -> list[str] | None:
    """Strip, verify checksum, split into comma fields. None → unusable line."""
    s = line.strip()
    if len(s) < 6 or s[0] not in "$!":
        return None
    if "*" not in s[1:]:
        return None  # checksum-mandatory: garbage protection (§8 "accurate")
    payload, checksum = s[1:].split("*", 1)
    if not verify_checksum(payload, checksum):
        return None
    return payload.split(",")


def _coord(value: str, hemisphere: str) -> float | None:
    """``ddmm.mmmm`` + N/S/E/W → signed degrees, or None when malformed."""
    if not value or hemisphere not in ("N", "S", "E", "W", "n", "s", "e", "w"):
        return None
    try:
        raw = float(value)
    except ValueError:
        return None
    if not math.isfinite(raw) or raw < 0:
        return None
    deg = int(raw // 100)
    minutes = raw - deg * 100
    if minutes >= 60.0:
        return None
    out = deg + minutes / 60.0
    return -out if hemisphere in ("S", "W", "s", "w") else out


def _num(value: str) -> float | None:
    try:
        f = float(value)
    except ValueError:
        return None
    return f if math.isfinite(f) else None


@dataclass(frozen=True, slots=True)
class GgaFix:
    """Position + fix-quality sentence fields."""

    time_utc: str
    lat: float
    lon: float
    quality: int
    num_sats: int
    hdop: float | None = None
    alt_m: float | None = None


@dataclass(frozen=True, slots=True)
class RmcFix:
    """Recommended-minimum sentence (status A/V is the cross-check)."""

    time_utc: str
    status: str
    lat: float
    lon: float
    speed_kt: float | None = None
    course: float | None = None
    date: str = ""


def parse_gga(fields: Sequence[str]) -> GgaFix | None:
    """fields = comma-split payload of a GGA sentence (talker+id included)."""
    if len(fields) < 10 or not fields[0].endswith(GGA):
        return None
    lat = _coord(fields[2], fields[3])
    lon = _coord(fields[4], fields[5])
    if lat is None or lon is None:
        return None
    try:
        quality = int(fields[6])
        num_sats = int(fields[7])
    except ValueError:
        return None
    return GgaFix(
        time_utc=fields[1],
        lat=lat,
        lon=lon,
        quality=quality,
        num_sats=num_sats,
        hdop=_num(fields[8]) if fields[8] else None,
        alt_m=_num(fields[9]) if fields[9] else None,
    )


def parse_rmc(fields: Sequence[str]) -> RmcFix | None:
    """fields = comma-split payload of an RMC sentence (talker+id included)."""
    if len(fields) < 9 or not fields[0].endswith(RMC):
        return None
    status = fields[2].strip().upper()
    if status not in ("A", "V"):
        return None
    lat = _coord(fields[3], fields[4])
    lon = _coord(fields[5], fields[6])
    if lat is None or lon is None:
        return None
    return RmcFix(
        time_utc=fields[1],
        status=status,
        lat=lat,
        lon=lon,
        speed_kt=_num(fields[7]) if fields[7] else None,
        course=_num(fields[8]) if fields[8] else None,
        date=fields[9] if len(fields) > 9 else "",
    )


def parse_sentence(line: str) -> GgaFix | RmcFix | None:
    """Parse one NMEA line → GgaFix/RmcFix, or None (bad checksum/format)."""
    fields = _split_sentence(line)
    if fields is None:
        return None
    if fields[0].endswith(GGA):
        return parse_gga(fields)
    if fields[0].endswith(RMC):
        return parse_rmc(fields)
    return None  # other sentence types (VTG, GST, …) are ignored


# ---------------------------------------------------------------------------
# merged fix + validity (§8 "accurate location")
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class GpsFix:
    """The merged view the runtime acts on (GGA position + RMC cross-check)."""

    lat: float
    lon: float
    quality: int
    num_sats: int
    hdop: float | None = None
    time_utc: str = ""
    #: None = no RMC seen; True/False = RMC status A/V (False vetoes).
    rmc_ok: bool | None = None

    @property
    def valid(self) -> bool:
        """True only when the position is authoritative enough to act on."""
        if self.quality < 1:  # GGA quality 0 = no fix
            return False
        if self.rmc_ok is False:  # RMC says invalid → contradictory, distrust
            return False
        if not (math.isfinite(self.lat) and math.isfinite(self.lon)):
            return False
        if not (-90.0 <= self.lat <= 90.0 and -180.0 <= self.lon <= 180.0):
            return False
        if abs(self.lat) < 1e-7 and abs(self.lon) < 1e-7:
            return False  # (0, 0) null island = receiver garbage
        return True


# ---------------------------------------------------------------------------
# churn rule (decided 2026-12-11) — pure functions, unit-tested
# ---------------------------------------------------------------------------


def haversine_nm(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Great-circle distance in nautical miles."""
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = p2 - p1
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    a = min(1.0, max(0.0, a))
    return 2 * EARTH_RADIUS_NM * math.asin(math.sqrt(a))


def gps_rebuild_threshold_nm(radius_nm: float, *, margin_nm: float = GPS_MARGIN_NM) -> float:
    """Rebuild only after moving ``radius − margin`` nm (floor: 1 nm)."""
    return max(GPS_REBUILD_FLOOR_NM, float(radius_nm) - float(margin_nm))


def overlay_rebuild_needed(
    *,
    fix: GpsFix,
    last_build_pos: tuple[float, float] | None,
    radius_nm: float,
) -> tuple[bool, str]:
    """The §8/P1.13 decision, isolated for testing.

    ``(needed, reason)``:

    * no overlay built yet (``last_build_pos is None``) → bootstrap (the
      first valid fix must produce *some* airport overlay);
    * moved ≥ ``radius − 5`` nm since the last build → rebuild;
    * otherwise → hold (the 1 Hz fix firehose must not churn the hotwords).
    """
    if not fix.valid:
        return False, "fix not accurate"
    if last_build_pos is None:
        return True, "bootstrap: first fix"
    moved = haversine_nm(*last_build_pos, fix.lat, fix.lon)
    threshold = gps_rebuild_threshold_nm(radius_nm)
    if moved >= threshold:
        return True, f"moved {moved:.1f} nm ≥ {threshold:.1f} nm threshold"
    return False, f"moved {moved:.1f} nm < {threshold:.1f} nm threshold"


# ---------------------------------------------------------------------------
# feeds
# ---------------------------------------------------------------------------


class ListNmeaFeed:
    """Simulated feed: a queue of lines (the P1.13 test feed).

    Queue-shaped on purpose: tests ``extend()`` fixes in stages and ``pump()``
    between assertions, so the runtime's churn rule is exercised at the exact
    moments the test chooses — the 1 Hz firehose without the clock.
    """

    def __init__(self, lines: Sequence[str] = ()) -> None:
        self._lines: deque[str] = deque(lines)

    def extend(self, lines: Sequence[str]) -> None:
        self._lines.extend(lines)

    def lines(self) -> Iterator[str]:
        while self._lines:
            yield self._lines.popleft()


class FileNmeaFeed:
    """Replay feed: NMEA lines from a file (dev/testing on macOS)."""

    def __init__(self, path: Path | str) -> None:
        self._path = Path(path)

    def lines(self) -> Iterator[str]:
        with self._path.open("r", encoding="utf-8", errors="replace") as fh:
            yield from fh


class SerialNmeaFeed:
    """Production feed: raw UART via ``os.open`` + ``termios``/``tty``.

    No pyserial (§12.4 dependency-light): raw mode + baud are set with the
    stdlib ``termios``/``tty`` modules; reads are ``select``+``os.read`` with
    a timeout so the owning thread can watch for silence and stop flags.
    """

    def __init__(self, device: str, baud: int = 9600) -> None:
        self.device = device
        self.baud = int(baud)
        self._fd: int | None = None

    def open(self) -> None:
        try:
            import termios  # noqa: PLC0415 — POSIX-only, lazy for imports
            import tty  # noqa: PLC0415
        except ImportError as exc:  # pragma: no cover — non-POSIX host
            raise GpsError(f"termios/tty unavailable on this platform: {exc}") from exc
        try:
            self._fd = os.open(self.device, os.O_RDONLY | os.O_NOCTTY)
        except OSError as exc:
            raise GpsError(f"cannot open GPS device {self.device!r}: {exc}") from exc
        try:
            tty.setraw(self._fd)
            attrs = termios.tcgetattr(self._fd)
            speed = getattr(termios, f"B{self.baud}", None)
            if speed is None:
                raise GpsError(
                    f"baud {self.baud} is not a termios speed constant on this platform"
                )
            if hasattr(termios, "cfsetispeed") and hasattr(termios, "cfsetospeed"):
                termios.cfsetispeed(attrs, speed)  # Linux/glibc (the Pi)
                termios.cfsetospeed(attrs, speed)
            else:
                # BSD/macOS: no cfset*speed helpers; the ispeed/ospeed slots
                # (indices 4/5 of the 7-entry attrs list) take the speed value
                # directly (B9600 == 9600 on Darwin).
                attrs[4] = attrs[5] = speed
            termios.tcsetattr(self._fd, termios.TCSANOW, attrs)
        except GpsError:
            self.close()
            raise
        except (OSError, ValueError) as exc:
            self.close()
            raise GpsError(f"cannot configure {self.device!r} @ {self.baud}: {exc}") from exc

    def read(self, timeout: float) -> bytes:
        """Up to 4 KiB, blocking at most ``timeout`` s (b"" on silence).

        Raises :class:`OSError` when the device node goes away (USB unplug):
        the owning :class:`GpsSource` reader thread turns that into a stale
        flag + backoff reconnect (P4.10) instead of spinning on a dead fd.
        """
        if self._fd is None:
            return b""
        ready, _, _ = select.select([self._fd], [], [], timeout)
        if not ready:
            return b""
        return os.read(self._fd, 4096)

    def close(self) -> None:
        fd, self._fd = self._fd, None
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass


# ---------------------------------------------------------------------------
# source
# ---------------------------------------------------------------------------


class GpsSource:
    """NMEA fix stream with callbacks.

    * **serial mode** (``device=…``): ``start()`` opens the UART and runs a
      reader thread; fixes arrive via ``on_fix``; silence > ``stale_sec``
      fires ``on_status("stale")`` once, resumption ``on_status("active")``.
    * **simulated mode** (``feed=…``, no device): no thread — the caller
      drives :meth:`pump` (tests) or a replay loop (dev).

    Callbacks run on the reader/pump thread; implement them thread-safe.
    """

    def __init__(
        self,
        *,
        device: str | None = None,
        baud: int = 9600,
        feed: ListNmeaFeed | FileNmeaFeed | None = None,
        on_fix: Callable[[GpsFix], None] | None = None,
        on_status: Callable[[str], None] | None = None,
        stale_sec: float = GPS_STALE_SEC,
        logger: logging.Logger | None = None,
    ) -> None:
        if device is None and feed is None:
            raise GpsError("GpsSource needs a device (serial) or a feed (simulated)")
        self.device = device
        self.baud = int(baud)
        self._feed = feed
        self._serial_feed: SerialNmeaFeed | None = None
        self._on_fix = on_fix
        self._on_status = on_status
        self._stale_sec = float(stale_sec)
        self._log = logger or _LOG

        self._lock = threading.Lock()
        self._gga: GgaFix | None = None
        self._rmc: RmcFix | None = None
        self._thread: threading.Thread | None = None
        self._stopping = threading.Event()
        self._stale = False
        self.fixes_seen = 0

    # -- callbacks -------------------------------------------------------------------

    def set_callbacks(
        self,
        *,
        on_fix: Callable[[GpsFix], None] | None = None,
        on_status: Callable[[str], None] | None = None,
    ) -> None:
        """Attach (or replace) callbacks — the runtime wires these even on
        injected sources so test feeds drive the *real* runtime logic."""
        if on_fix is not None:
            self._on_fix = on_fix
        if on_status is not None:
            self._on_status = on_status

    # -- state ---------------------------------------------------------------------

    @property
    def stale(self) -> bool:
        with self._lock:
            return self._stale

    def current_fix(self) -> GpsFix | None:
        """Merged latest fix (GGA position, RMC cross-check), or None."""
        with self._lock:
            return self._merge_locked()

    def _merge_locked(self) -> GpsFix | None:
        g = self._gga
        if g is None:
            return None
        rmc_ok = None if self._rmc is None else (self._rmc.status == "A")
        return GpsFix(
            lat=g.lat,
            lon=g.lon,
            quality=g.quality,
            num_sats=g.num_sats,
            hdop=g.hdop,
            time_utc=g.time_utc,
            rmc_ok=rmc_ok,
        )

    # -- lifecycle -------------------------------------------------------------------

    def start(self) -> None:
        """Serial mode: open the UART + reader thread. Simulated: no-op."""
        if self._feed is not None and self.device is None:
            return  # pump-driven; nothing to start
        if self._thread is not None:
            return
        if self.device is None:
            raise GpsError("no device configured for serial GPS")
        self._serial_feed = SerialNmeaFeed(self.device, self.baud)
        self._serial_feed.open()
        self._stopping.clear()
        self._thread = threading.Thread(target=self._run_serial, name="gps", daemon=True)
        self._thread.start()
        self._status("opened")
        self._log.info("GPS source open: %s @ %d baud", self.device, self.baud)

    def close(self) -> None:
        self._stopping.set()
        t, self._thread = self._thread, None
        if t is not None and t.is_alive():
            t.join(timeout=2.0)
        if self._serial_feed is not None:
            self._serial_feed.close()
            self._serial_feed = None

    def pump(self) -> int:
        """Simulated mode: drain the feed synchronously; returns lines seen."""
        if self._feed is None:
            raise GpsError("pump() requires an injected feed (simulated mode)")
        count = 0
        for line in self._feed.lines():
            count += 1
            self._handle_line(line)
        return count

    # -- internals ---------------------------------------------------------------------

    def _run_serial(self) -> None:
        feed = self._serial_feed
        assert feed is not None
        buf = b""
        last_line = time.monotonic()
        backoff = _RECONNECT_BACKOFF_START_SEC
        while not self._stopping.is_set():
            try:
                chunk = feed.read(timeout=0.5)
            except OSError as exc:
                # Device node vanished (USB GPS unplugged, P4.10): flag stale
                # and reopen with exponential backoff until it reappears or
                # we're stopped. ``_stopping.wait`` makes close() interrupt.
                feed.close()
                with self._lock:
                    became_stale = not self._stale
                    self._stale = True
                if became_stale:
                    self._status("stale")
                self._log.warning(
                    "GPS device %s lost (%s); reconnecting in %.1fs",
                    self.device,
                    exc,
                    backoff,
                )
                while not self._stopping.is_set():
                    if self._stopping.wait(backoff):
                        return
                    backoff = min(backoff * 2, _RECONNECT_BACKOFF_MAX_SEC)
                    try:
                        feed.open()
                    except GpsError:
                        continue  # still gone — back off and retry
                    break
                else:
                    return  # stopped while the device was still gone
                self._log.info("GPS device %s reopened", self.device)
                self._status("opened")
                backoff = _RECONNECT_BACKOFF_START_SEC
                last_line = time.monotonic()
                buf = b""
                continue
            if chunk:
                last_line = time.monotonic()
                with self._lock:
                    was_stale = self._stale
                    self._stale = False
                if was_stale:
                    self._status("active")
                buf += chunk
                while b"\n" in buf:
                    raw, buf = buf.split(b"\n", 1)
                    line = raw.decode("ascii", "replace").strip()
                    if line:
                        self._handle_line(line)
                        last_line = time.monotonic()
                if len(buf) > _MAX_NMEA_BUF_BYTES:
                    self._log.warning("GPS line buffer exceeded %d bytes; discarding", _MAX_NMEA_BUF_BYTES)
                    buf = b""
            else:
                with self._lock:
                    silent = time.monotonic() - last_line > self._stale_sec
                    became_stale = silent and not self._stale
                    if became_stale:
                        self._stale = True
                if became_stale:
                    self._status("stale")
        # drain whatever arrived after the stop flag
        try:
            buf = feed.read(timeout=0.0) + buf
        except Exception:  # noqa: BLE001 — teardown
            pass

    def _handle_line(self, line: str) -> None:
        parsed = parse_sentence(line)
        if parsed is None:
            return
        with self._lock:
            if isinstance(parsed, GgaFix):
                self._gga = parsed
            else:
                self._rmc = parsed
            fix = self._merge_locked()
            self.fixes_seen += 1
        if fix is not None and self._on_fix is not None:
            try:
                self._on_fix(fix)
            except Exception:  # noqa: BLE001 — a broken sink must not kill GPS
                self._log.exception("on_fix callback raised")

    def _status(self, status: str) -> None:
        if self._on_status is None:
            return
        try:
            self._on_status(status)
        except Exception:  # noqa: BLE001
            self._log.exception("on_status callback raised")
