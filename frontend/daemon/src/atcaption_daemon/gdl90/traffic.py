"""Thread-safe active nearby ADS-B traffic table for GDL 90 targets.

Pure stdlib (§12.4).
"""

from __future__ import annotations

import math
import re
import threading
import time
from dataclasses import dataclass
from typing import Callable

from atcaption_daemon.gdl90.messages import Gdl90Report
from atcaption_daemon.gps import haversine_nm

__all__ = [
    "DEFAULT_MAX_AIRCRAFT",
    "DEFAULT_TRAFFIC_RADIUS_NM",
    "DEFAULT_TRAFFIC_TTL_SEC",
    "Gdl90TrafficTable",
    "TrafficEntry",
    "normalize_callsign",
    "valid_coord",
]

DEFAULT_TRAFFIC_TTL_SEC = 180.0
DEFAULT_TRAFFIC_RADIUS_NM = 20.0
DEFAULT_MAX_AIRCRAFT = 30

_CALLSIGN_CLEAN_RE = re.compile(r"[^A-Z0-9]+")


def normalize_callsign(raw: str) -> str:
    cleaned = _CALLSIGN_CLEAN_RE.sub("", raw.upper())
    return cleaned if len(cleaned) >= 2 else ""


def valid_coord(lat: float, lon: float) -> bool:
    if not (math.isfinite(lat) and math.isfinite(lon)):
        return False
    if not (-90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0):
        return False
    if abs(lat) < 1e-7 and abs(lon) < 1e-7:
        return False
    return True


@dataclass(slots=True)
class TrafficEntry:
    icao: str
    callsign: str
    lat: float
    lon: float
    alt_ft: int | None
    last_seen: float


class Gdl90TrafficTable:
    """Thread-safe active nearby ADS-B traffic store keyed by ICAO hex."""

    def __init__(
        self,
        *,
        ttl_sec: float = DEFAULT_TRAFFIC_TTL_SEC,
        max_radius_nm: float = DEFAULT_TRAFFIC_RADIUS_NM,
        max_aircraft: int = DEFAULT_MAX_AIRCRAFT,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._ttl_sec = max(1.0, float(ttl_sec))
        self._max_radius_nm = max(1.0, float(max_radius_nm))
        self._max_aircraft = max(1, int(max_aircraft))
        self._clock = clock
        self._lock = threading.Lock()
        self._entries: dict[str, TrafficEntry] = {}

    def update(self, report: Gdl90Report, *, now: float | None = None) -> None:
        cs = normalize_callsign(report.callsign)
        if not cs:
            return
        t = self._clock() if now is None else float(now)
        with self._lock:
            self._entries[report.icao] = TrafficEntry(
                icao=report.icao,
                callsign=cs,
                lat=report.lat,
                lon=report.lon,
                alt_ft=report.alt_ft,
                last_seen=t,
            )

    def prune(self, *, now: float | None = None) -> int:
        t = self._clock() if now is None else float(now)
        with self._lock:
            return self._prune_locked(t)

    def _prune_locked(self, now: float) -> int:
        expired = [
            icao for icao, ent in self._entries.items() if (now - ent.last_seen) > self._ttl_sec
        ]
        for icao in expired:
            del self._entries[icao]
        return len(expired)

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()

    def active_callsigns(
        self,
        *,
        ownship_pos: tuple[float, float] | None = None,
        ownship_callsign: str | None = None,
        now: float | None = None,
    ) -> tuple[str, ...]:
        t = self._clock() if now is None else float(now)
        own = normalize_callsign(ownship_callsign or "")
        with self._lock:
            self._prune_locked(t)
            entries = list(self._entries.values())

        has_pos = ownship_pos is not None and valid_coord(*ownship_pos)
        ranked: list[tuple[float, float, str]] = []
        for ent in entries:
            if own and ent.callsign == own:
                continue
            if has_pos and valid_coord(ent.lat, ent.lon):
                dist = haversine_nm(ownship_pos[0], ownship_pos[1], ent.lat, ent.lon)
                if dist > self._max_radius_nm:
                    continue
            else:
                dist = float("inf")
            ranked.append((dist, -ent.last_seen, ent.callsign))

        ranked.sort(key=lambda item: (item[0], item[1]))
        out: list[str] = []
        seen: set[str] = set()
        for _, _, cs in ranked:
            if cs in seen:
                continue
            seen.add(cs)
            out.append(cs)
            if len(out) >= self._max_aircraft:
                break
        return tuple(out)

    def count(
        self,
        *,
        ownship_pos: tuple[float, float] | None = None,
        ownship_callsign: str | None = None,
        now: float | None = None,
    ) -> int:
        return len(
            self.active_callsigns(
                ownship_pos=ownship_pos,
                ownship_callsign=ownship_callsign,
                now=now,
            )
        )
