"""UDP:4000 GDL 90 receiver (and socketless passive test driver).

Pure stdlib (§12.4).
"""

from __future__ import annotations

import logging
import socket
import threading
import time
from typing import Any, Callable

from atcaption_daemon.gdl90.framing import iter_frames
from atcaption_daemon.gdl90.messages import (
    DEFAULT_REGISTRY,
    MSG_OWNSHIP,
    MSG_TRAFFIC,
    Gdl90Heartbeat,
    Gdl90ParserRegistry,
    Gdl90Report,
)
from atcaption_daemon.gdl90.traffic import (
    DEFAULT_MAX_AIRCRAFT,
    DEFAULT_TRAFFIC_RADIUS_NM,
    DEFAULT_TRAFFIC_TTL_SEC,
    Gdl90TrafficTable,
    valid_coord,
)
from atcaption_daemon.gps import GpsFix

__all__ = [
    "DEFAULT_GDL90_HOST",
    "DEFAULT_GDL90_PORT",
    "DEFAULT_GDL90_STALE_SEC",
    "Gdl90Source",
    "parse_gdl90_addr",
]

_LOG = logging.getLogger("atcaption_daemon.gdl90")

DEFAULT_GDL90_HOST = "127.0.0.1"
DEFAULT_GDL90_PORT = 4000
DEFAULT_GDL90_STALE_SEC = 10.0


def parse_gdl90_addr(raw: str) -> tuple[str, int] | None:
    """Parse ``host:port`` (or ``off``/``none``/``disabled`` -> ``None``)."""
    s = raw.strip()
    if not s or s.lower() in ("off", "none", "disabled"):
        return None
    if ":" not in s:
        raise ValueError(f"GDL 90 address must be 'host:port' or 'off', got {raw!r}")
    host, port_s = s.rsplit(":", 1)
    host = host.strip() or "0.0.0.0"
    try:
        port = int(port_s)
    except ValueError as exc:
        raise ValueError(f"invalid GDL 90 port in {raw!r}") from exc
    if not (1 <= port <= 65535):
        raise ValueError(f"GDL 90 port out of range (1-65535): {port}")
    return host, port


class Gdl90Source:
    """UDP:4000 (or passive test-driven) GDL 90 receiver."""

    def __init__(
        self,
        *,
        host: str = DEFAULT_GDL90_HOST,
        port: int = DEFAULT_GDL90_PORT,
        ttl_sec: float = DEFAULT_TRAFFIC_TTL_SEC,
        max_radius_nm: float = DEFAULT_TRAFFIC_RADIUS_NM,
        max_aircraft: int = DEFAULT_MAX_AIRCRAFT,
        stale_sec: float = DEFAULT_GDL90_STALE_SEC,
        passive: bool = False,
        clock: Callable[[], float] = time.monotonic,
        registry: Gdl90ParserRegistry | None = None,
        on_fix: Callable[[GpsFix], None] | None = None,
        on_status: Callable[[str], None] | None = None,
        on_traffic: Callable[[], None] | None = None,
        on_message: Callable[[Any], None] | None = None,
        logger: logging.Logger | None = None,
    ) -> None:
        self.host = host
        self.port = int(port)
        self.stale_sec = max(0.5, float(stale_sec))
        self._passive = bool(passive)
        self._clock = clock
        self._registry = registry if registry is not None else DEFAULT_REGISTRY
        self._on_fix = on_fix
        self._on_status = on_status
        self._on_traffic = on_traffic
        self._on_message = on_message
        self._log = logger or _LOG

        self.traffic = Gdl90TrafficTable(
            ttl_sec=ttl_sec,
            max_radius_nm=max_radius_nm,
            max_aircraft=max_aircraft,
            clock=clock,
        )

        self._lock = threading.Lock()
        self._available = False
        self._last_packet_at = 0.0
        self._heartbeat_gps_valid: bool | None = None
        self._ownship_gps_valid = False
        self._ownship_pos: tuple[float, float] | None = None

        self._sock: socket.socket | None = None
        self._bound_port: int | None = None
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    @property
    def available(self) -> bool:
        with self._lock:
            return self._available

    @property
    def bound_port(self) -> int | None:
        return self._bound_port

    @property
    def ownship_pos(self) -> tuple[float, float] | None:
        with self._lock:
            return self._ownship_pos

    def set_callbacks(
        self,
        *,
        on_fix: Callable[[GpsFix], None] | None = None,
        on_status: Callable[[str], None] | None = None,
        on_traffic: Callable[[], None] | None = None,
        on_message: Callable[[Any], None] | None = None,
    ) -> None:
        self._on_fix = on_fix
        self._on_status = on_status
        self._on_traffic = on_traffic
        if on_message is not None:
            self._on_message = on_message

    def start(self) -> None:
        if self._passive or self._thread is not None:
            return
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            reuse_port = getattr(socket, "SO_REUSEPORT", None)
            if reuse_port is not None:
                try:
                    sock.setsockopt(socket.SOL_SOCKET, reuse_port, 1)
                except OSError:
                    pass
            sock.bind((self.host, self.port))
            sock.settimeout(0.5)
        except BaseException:
            sock.close()
            raise
        self._sock = sock
        self._bound_port = sock.getsockname()[1]
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name="gdl90-udp", daemon=True)
        self._thread.start()

    def close(self) -> None:
        self._stop.set()
        sock, self._sock = self._sock, None
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass
        thread, self._thread = self._thread, None
        if thread is not None and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=2.0)

    def active_callsigns(
        self,
        *,
        ownship_pos: tuple[float, float] | None = None,
        ownship_callsign: str | None = None,
        now: float | None = None,
    ) -> tuple[str, ...]:
        with self._lock:
            avail = self._available
            pos = ownship_pos if ownship_pos is not None else self._ownship_pos
        if not avail:
            return ()
        return self.traffic.active_callsigns(
            ownship_pos=pos,
            ownship_callsign=ownship_callsign,
            now=now,
        )

    def feed_datagram(self, datagram: bytes, *, now: float | None = None) -> int:
        """Decode and dispatch all valid GDL 90 frames in one datagram."""
        t = self._clock() if now is None else float(now)
        frames = list(iter_frames(datagram))
        if not frames:
            return 0

        became_active = False
        with self._lock:
            self._last_packet_at = t
            if not self._available:
                self._available = True
                became_active = True

        if became_active and self._on_status is not None:
            self._on_status("active")

        saw_traffic = False
        for payload in frames:
            try:
                msg = self._registry.parse(payload)
            except Exception:  # noqa: BLE001 — fail-open on malformed bytes
                self._log.debug("ignoring malformed GDL 90 frame")
                continue
            if msg is None:
                continue
            if isinstance(msg, Gdl90Heartbeat):
                self._handle_heartbeat(msg)
            elif isinstance(msg, Gdl90Report):
                if msg.msg_id == MSG_OWNSHIP:
                    self._handle_ownship(msg)
                elif msg.msg_id == MSG_TRAFFIC:
                    self.traffic.update(msg, now=t)
                    saw_traffic = True
            if self._on_message is not None:
                try:
                    self._on_message(msg)
                except Exception:  # noqa: BLE001
                    self._log.exception("on_message callback raised")
        if saw_traffic and self._on_traffic is not None:
            self._on_traffic()
        return len(frames)

    def check_stale(self, *, now: float | None = None) -> bool:
        """Mark the link offline and clear stale traffic after ``stale_sec`` silence."""
        t = self._clock() if now is None else float(now)
        became_stale = False
        with self._lock:
            if self._available and (t - self._last_packet_at) > self.stale_sec:
                self._available = False
                self._heartbeat_gps_valid = None
                self._ownship_gps_valid = False
                became_stale = True
        if became_stale:
            self.traffic.clear()
            if self._on_status is not None:
                self._on_status("stale")
        return became_stale

    def _handle_heartbeat(self, hb: Gdl90Heartbeat) -> None:
        emit_invalid = False
        with self._lock:
            prev = self._heartbeat_gps_valid
            self._heartbeat_gps_valid = hb.gps_valid
            if not hb.gps_valid and (prev is True or self._ownship_gps_valid):
                self._ownship_gps_valid = False
                emit_invalid = True
        if emit_invalid and self._on_fix is not None:
            self._on_fix(GpsFix(lat=0.0, lon=0.0, quality=0, num_sats=0, rmc_ok=False))

    def _handle_ownship(self, rpt: Gdl90Report) -> None:
        with self._lock:
            hb_ok = self._heartbeat_gps_valid is not False
            valid = hb_ok and valid_coord(rpt.lat, rpt.lon) and (rpt.nic > 0 or rpt.nacp > 0)
            self._ownship_gps_valid = valid
            if valid:
                self._ownship_pos = (rpt.lat, rpt.lon)
        if self._on_fix is not None:
            self._on_fix(
                GpsFix(
                    lat=rpt.lat if valid else 0.0,
                    lon=rpt.lon if valid else 0.0,
                    quality=1 if valid else 0,
                    num_sats=8 if valid else 0,
                    rmc_ok=valid,
                )
            )

    def _handle_traffic(self, rpt: Gdl90Report, now: float) -> None:
        self.traffic.update(rpt, now=now)
        if self._on_traffic is not None:
            self._on_traffic()

    def _loop(self) -> None:
        sock = self._sock
        if sock is None:
            return
        while not self._stop.is_set():
            try:
                data, _ = sock.recvfrom(4096)
            except socket.timeout:
                self.check_stale()
                continue
            except OSError:
                break
            self.feed_datagram(data)
            self.check_stale()
