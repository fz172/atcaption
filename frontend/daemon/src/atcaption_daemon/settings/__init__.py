"""Daemon-owned settings store (REQUIREMENTS §7.2, §10, task P1.8).

One JSON file, one writer (the daemon), atomic updates — the unified store
decision **B1** (§14): font size lives here too (UI reads it via ``get_state``),
so there is a single power-loss story.

Durability model (the done-when): writes go to a temp file in the same
directory → ``flush`` + ``fsync`` → ``os.replace`` (atomic rename on POSIX) →
directory ``fsync``. A SIGKILL (or power loss) at any point leaves **either
the old or the new** file at the target path — never a torn write.

Corruption tolerance: an unparseable, truncated, or wrong-version file falls
back to defaults and sets :attr:`SettingsStore.last_load_error` /
:attr:`corrupt` so the IPC layer can emit a ``diagnostics`` event (§9) —
the daemon never dies on a bad settings file.

Pure stdlib (``json``, ``os``, ``dataclasses``) — §12.4.
"""

from __future__ import annotations

import json
import logging
import math
import os
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any

__all__ = ["Settings", "SettingsStore", "SETTINGS_VERSION"]

_LOG = logging.getLogger("atcaption_daemon.settings")

SETTINGS_VERSION = 1

# -- defaults (§4: radius 50 nm; squelch default from the gate calibration) ----

DEFAULT_RADIUS_NM = 50.0
DEFAULT_SQUELCH = 0.0063  # ≈ -44 dBFS
DEFAULT_FONT_SIZE = 24
DEFAULT_LOGGING_ENABLED = True
DEFAULT_GDL90_ENABLED = True
DEFAULT_GDL90_HOST = "127.0.0.1"
DEFAULT_GDL90_PORT = 4000

#: Hotword radius clamp (decided 2026-12-11): 20–100 nm. The shared contract
#: decoder only range-checks ``> 0``; this store is the authoritative clamp
#: (§7.2 — invalid values clamp to the range, never reject).
_RADIUS_RANGE = (20.0, 100.0)
_SQUELCH_RANGE = (0.0005, 1.0)
_FONT_RANGE = (18, 34)
#: Same cap as the hotword stack's callsign validation (reject, never truncate).
_CALLSIGN_MAX = 16
_IDENT_MAX = 8

#: NMEA baud rates accepted for ``gps_baud`` (9600 is the GPS-hat default).
_GPS_BAUDS = (1200, 4800, 9600, 19200, 38400, 57600, 115200)


@dataclass(frozen=True, slots=True)
class Settings:
    """The unified settings snapshot (§7.2 + B1)."""

    location_ident: str | None = None
    lat: float | None = None
    lon: float | None = None
    radius_nm: float = DEFAULT_RADIUS_NM
    callsign: str = ""
    squelch: float = DEFAULT_SQUELCH
    logging_enabled: bool = DEFAULT_LOGGING_ENABLED
    audio_device: str | None = None
    font_size: int = DEFAULT_FONT_SIZE
    #: Standalone NMEA GPS serial device (e.g. the Stratux USB GPS
    #: ``/dev/ttyACM0``); None = no GPS hardware (Q3 — the no-GPS path must
    #: work fully unchanged; GDL 90 ownship is the primary GPS path, §8).
    gps_device: str | None = None
    gps_baud: int = 9600
    #: §9 diagnostic-log root; None → platform default (/var/lib/atcaption/logs).
    logs_dir: str | None = None
    gdl90_enabled: bool = DEFAULT_GDL90_ENABLED
    gdl90_host: str = DEFAULT_GDL90_HOST
    gdl90_port: int = DEFAULT_GDL90_PORT

    def to_dict(self) -> dict[str, Any]:
        return {
            "location_ident": self.location_ident,
            "lat": self.lat,
            "lon": self.lon,
            "radius_nm": self.radius_nm,
            "callsign": self.callsign,
            "squelch": self.squelch,
            "logging_enabled": self.logging_enabled,
            "audio_device": self.audio_device,
            "font_size": self.font_size,
            "gps_device": self.gps_device,
            "gps_baud": self.gps_baud,
            "logs_dir": self.logs_dir,
            "gdl90_enabled": self.gdl90_enabled,
            "gdl90_host": self.gdl90_host,
            "gdl90_port": self.gdl90_port,
        }


def _clamp_finite(value: Any, lo: float, hi: float, default: float) -> float:
    try:
        f = float(value)
    except (TypeError, ValueError):
        return default
    if not math.isfinite(f):
        return default
    return min(max(f, lo), hi)


def _clean_ident(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    s = value.strip().upper()
    return s[:_IDENT_MAX] if s else None


def _clean_callsign(value: Any) -> str:
    if not isinstance(value, str):
        return ""
    s = " ".join(value.split()).upper()
    return s if 0 < len(s) <= _CALLSIGN_MAX else ""


def _sanitize(raw: dict[str, Any]) -> Settings:
    """Lenient reader: unknown keys ignored, bad values → defaults (§7.2)."""
    lat = raw.get("lat")
    lon = raw.get("lon")
    lat_f = float(lat) if isinstance(lat, (int, float)) and math.isfinite(float(lat)) else None
    lon_f = float(lon) if isinstance(lon, (int, float)) and math.isfinite(float(lon)) else None
    if lat_f is not None and not -90.0 <= lat_f <= 90.0:
        lat_f = None
    if lon_f is not None and not -180.0 <= lon_f <= 180.0:
        lon_f = None
    if (lat_f is None) != (lon_f is None):  # half-present pair → drop both
        lat_f = lon_f = None

    device = raw.get("audio_device")
    if not isinstance(device, str) or not device.strip():
        device = None

    gps_device = raw.get("gps_device")
    if not isinstance(gps_device, str) or not gps_device.strip():
        gps_device = None  # None = no GPS hardware (Q3)

    gps_baud = raw.get("gps_baud", 9600)
    try:
        gps_baud_i = int(gps_baud)
    except (TypeError, ValueError):
        gps_baud_i = 9600
    if gps_baud_i not in _GPS_BAUDS:
        gps_baud_i = 9600

    logs_dir = raw.get("logs_dir")
    if not isinstance(logs_dir, str) or not logs_dir.strip():
        logs_dir = None

    font = raw.get("font_size", DEFAULT_FONT_SIZE)
    try:
        font_i = int(font)
    except (TypeError, ValueError):
        font_i = DEFAULT_FONT_SIZE
    font_i = min(max(font_i, _FONT_RANGE[0]), _FONT_RANGE[1])

    raw_logging = raw.get("logging_enabled", DEFAULT_LOGGING_ENABLED)
    logging_enabled = (
        raw_logging if isinstance(raw_logging, bool) else DEFAULT_LOGGING_ENABLED
    )

    raw_gdl90_enabled = raw.get("gdl90_enabled", DEFAULT_GDL90_ENABLED)
    gdl90_enabled = (
        raw_gdl90_enabled if isinstance(raw_gdl90_enabled, bool) else DEFAULT_GDL90_ENABLED
    )

    raw_gdl90_host = raw.get("gdl90_host", DEFAULT_GDL90_HOST)
    gdl90_host = (
        raw_gdl90_host.strip()
        if isinstance(raw_gdl90_host, str) and raw_gdl90_host.strip()
        else DEFAULT_GDL90_HOST
    )

    raw_gdl90_port = raw.get("gdl90_port", DEFAULT_GDL90_PORT)
    try:
        gdl90_port_i = int(raw_gdl90_port) if not isinstance(raw_gdl90_port, bool) else DEFAULT_GDL90_PORT
    except (TypeError, ValueError):
        gdl90_port_i = DEFAULT_GDL90_PORT
    if not (1 <= gdl90_port_i <= 65535):
        gdl90_port_i = DEFAULT_GDL90_PORT

    return Settings(
        location_ident=_clean_ident(raw.get("location_ident")),
        lat=lat_f,
        lon=lon_f,
        radius_nm=_clamp_finite(raw.get("radius_nm", DEFAULT_RADIUS_NM), *_RADIUS_RANGE, DEFAULT_RADIUS_NM),
        callsign=_clean_callsign(raw.get("callsign")),
        squelch=_clamp_finite(raw.get("squelch", DEFAULT_SQUELCH), *_SQUELCH_RANGE, DEFAULT_SQUELCH),
        logging_enabled=logging_enabled,  # strict bool (§7.1 convention)
        audio_device=device,
        font_size=font_i,
        gps_device=gps_device,
        gps_baud=gps_baud_i,
        logs_dir=logs_dir,
        gdl90_enabled=gdl90_enabled,
        gdl90_host=gdl90_host,
        gdl90_port=gdl90_port_i,
    )


class SettingsStore:
    """Load-at-start, atomic-save, corrupt→defaults settings persistence."""

    def __init__(self, path: Path | str) -> None:
        self._path = Path(path)
        self._lock = threading.RLock()
        self._settings = Settings()
        self.corrupt = False
        self.last_load_error: str | None = None

    @property
    def path(self) -> Path:
        return self._path

    @property
    def current(self) -> Settings:
        with self._lock:
            return self._settings

    # -- load ----------------------------------------------------------------------

    def load(self) -> Settings:
        """Read the settings file; on any problem fall back to defaults.

        Sets :attr:`corrupt` / :attr:`last_load_error` for the diagnostics
        event (§9); never raises.
        """
        with self._lock:
            self.corrupt = False
            self.last_load_error = None
            try:
                raw_text = self._path.read_text(encoding="utf-8")
            except FileNotFoundError:
                self._settings = Settings()  # first boot: defaults, not "corrupt"
                return self._settings
            except OSError as exc:
                self.corrupt = True
                self.last_load_error = f"cannot read {self._path}: {exc}"
                self._settings = Settings()
                return self._settings

            try:
                doc = json.loads(raw_text)
            except ValueError as exc:
                self.corrupt = True
                self.last_load_error = f"malformed JSON in {self._path}: {exc}"
                self._settings = Settings()
                return self._settings
            if not isinstance(doc, dict):
                self.corrupt = True
                self.last_load_error = f"settings root is {type(doc).__name__}, expected object"
                self._settings = Settings()
                return self._settings
            version = doc.get("v")
            if version != SETTINGS_VERSION:
                self.corrupt = True
                self.last_load_error = f"unsupported settings version {version!r} (want {SETTINGS_VERSION})"
                self._settings = Settings()
                return self._settings

            self._settings = _sanitize(doc)
            return self._settings

    # -- save ----------------------------------------------------------------------

    def save(self, settings: Settings | None = None) -> None:
        """Atomically persist (tmp → fsync → rename → dir fsync).

        Raises OSError only if the *directory* is unwritable — callers that
        must survive disk failures can catch and continue with the in-memory
        state (the UI gets an error ack instead, §7.1).
        """
        with self._lock:
            settings = settings or self._settings
            doc = {"v": SETTINGS_VERSION, **settings.to_dict()}
            payload = (json.dumps(doc, indent=2, sort_keys=True) + "\n").encode("utf-8")

            self._path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self._path.with_name(
                f"{self._path.name}.tmp.{os.getpid()}.{threading.get_ident()}"
            )
            try:
                with open(tmp, "wb") as f:
                    f.write(payload)
                    f.flush()
                    os.fsync(f.fileno())
                os.replace(tmp, self._path)  # atomic on POSIX
                self._fsync_dir(self._path.parent)
            except BaseException:
                try:
                    tmp.unlink(missing_ok=True)
                except OSError:
                    pass
                raise
            self._settings = settings

    def apply(self, **changes: Any) -> Settings:
        """Validate + merge changes, persist, and return the new snapshot.

        Unknown keys raise ``ValueError`` (typos in command handlers must not
        be silently dropped); invalid *values* clamp to range defaults (§7.2).
        """
        with self._lock:
            allowed = set(Settings().to_dict())
            unknown = set(changes) - allowed
            if unknown:
                raise ValueError(f"unknown settings keys: {sorted(unknown)}")
            merged_doc = {**self._settings.to_dict(), **changes}
            new = _sanitize(merged_doc)
            self.save(new)
            return new

    # -- internals -------------------------------------------------------------------

    @staticmethod
    def _fsync_dir(directory: Path) -> None:
        """Persist the rename itself (POSIX directory fsync)."""
        fd = os.open(directory, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
