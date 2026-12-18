"""ATCaption daemon↔UI IPC contract (REQUIREMENTS §7.1).

Wire format: **AF_UNIX stream socket, newline-delimited JSON** — one UTF-8
JSON object per line. Every frame carries a single envelope::

    {"v": 1, "type": "<frame-type>", ...payload fields...}

Event and command type spaces are disjoint, so a received frame is an event
iff its ``type`` is in :data:`EVENT_TYPES`.

Single source of truth: ``frontend/ipc/contract.json`` (with golden sample
frames). The Dart mirror lives in ``frontend/app/lib/ipc/contract.dart``.
Both sides' test suites parse the same golden samples.

Conventions:
* ``utc_start`` — ISO-8601 UTC with ``Z`` suffix (``2026-12-11T12:34:56Z``).
* Decoders ignore unknown fields (lenient reader); encoders emit contract
  fields only. A ``v`` mismatch is a hard error.
* ``is_ownship`` and friends are strict ``bool`` (never ``0``/``1``).
"""

from __future__ import annotations

import json
import math
from dataclasses import dataclass, field, fields
from datetime import datetime
from typing import Any, ClassVar

CONTRACT_VERSION = 1

#: Valid ``status.state`` / ``state.rx`` values.
RX_STATES = ("listening", "transcribing", "paused", "error")
#: Valid ``diagnostics.level`` values.
DIAG_LEVELS = ("info", "warn", "error")

EVENT_TYPES = frozenset(
    {
        "transcript.partial",
        "transcript.final",
        "status",
        "diagnostics",
        "state",
        "ack",
    }
)
COMMAND_TYPES = frozenset(
    {
        "set_location",
        "set_hotword_radius",
        "set_squelch",
        "set_callsign",
        "set_logging",
        "set_font_size",
        "pause",
        "resume",
        "get_state",
    }
)


class ContractError(ValueError):
    """Raised when a frame violates the wire contract."""


# --------------------------------------------------------------------------
# field validation helpers (strict on known fields, lenient on extras)
# --------------------------------------------------------------------------


def _key(d: dict[str, Any], name: str) -> Any:
    if name not in d:
        raise ContractError(f"missing field '{name}'")
    return d[name]


def _str(d: dict[str, Any], name: str, *, nonempty: bool = False) -> str:
    v = _key(d, name)
    if not isinstance(v, str):
        raise ContractError(f"field '{name}' must be a string, got {type(v).__name__}")
    if nonempty and not v.strip():
        raise ContractError(f"field '{name}' must be non-empty")
    return v


def _bool(d: dict[str, Any], name: str) -> bool:
    v = _key(d, name)
    if not isinstance(v, bool):
        raise ContractError(f"field '{name}' must be a bool, got {type(v).__name__}")
    return v


def _int(d: dict[str, Any], name: str) -> int:
    v = _key(d, name)
    if not isinstance(v, int) or isinstance(v, bool):
        raise ContractError(f"field '{name}' must be an int, got {type(v).__name__}")
    return v


def _int_or_null(d: dict[str, Any], name: str) -> int | None:
    """Optional int: missing key and explicit null both mean None."""
    if name not in d or d[name] is None:
        return None
    return _int(d, name)


def _bool_or_null(d: dict[str, Any], name: str) -> bool | None:
    """Optional bool: missing key and explicit null both mean None."""
    if name not in d or d[name] is None:
        return None
    return _bool(d, name)


def _float(d: dict[str, Any], name: str) -> float:
    v = _key(d, name)
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        raise ContractError(f"field '{name}' must be a number, got {type(v).__name__}")
    out = float(v)
    if not math.isfinite(out):
        raise ContractError(f"field '{name}' must be finite")
    return out


def _utc(d: dict[str, Any], name: str) -> str:
    v = _str(d, name, nonempty=True)
    if not v.endswith("Z"):
        raise ContractError(f"field '{name}' must be UTC with 'Z' suffix, got '{v}'")
    try:
        datetime.fromisoformat(v.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ContractError(f"field '{name}' is not valid ISO-8601: '{v}'") from exc
    return v


def _dict(d: dict[str, Any], name: str) -> dict[str, Any]:
    v = _key(d, name)
    if not isinstance(v, dict):
        raise ContractError(f"field '{name}' must be an object, got {type(v).__name__}")
    return v


def _list_of_dicts(d: dict[str, Any], name: str) -> list[dict[str, Any]]:
    v = _key(d, name)
    if not isinstance(v, list):
        raise ContractError(f"field '{name}' must be an array, got {type(v).__name__}")
    for i, item in enumerate(v):
        if not isinstance(item, dict):
            raise ContractError(f"field '{name}[{i}]' must be an object")
    return v


def _string_list_or_null(d: dict[str, Any], name: str) -> list[str] | None:
    """Optional array of strings: missing key and explicit null both mean None."""
    if name not in d or d[name] is None:
        return None
    v = d[name]
    if not isinstance(v, list):
        raise ContractError(f"field '{name}' must be an array, got {type(v).__name__}")
    for i, item in enumerate(v):
        if not isinstance(item, str):
            raise ContractError(f"field '{name}[{i}]' must be a string, got {type(item).__name__}")
    return v


def _str_or_null(d: dict[str, Any], name: str) -> str | None:
    """Optional string: missing key and explicit null both mean None."""
    if name not in d or d[name] is None:
        return None
    return _str(d, name)


def _hotwords_or_null(d: dict[str, Any], where: str) -> dict[str, Any] | None:
    """Validate the optional ``state.hotwords`` diagnostics payload (§8).

    Shape: ``{version, boost, overlay_id, static_atc, static_airlines,
    overlay, callsign}`` — every key optional; the three phrase lists are
    string arrays, ``version`` an int, ``boost`` a finite number,
    ``overlay_id``/``callsign`` strings. Unknown keys are tolerated (the
    module is strict on known fields, lenient on extras).
    """
    if "hotwords" not in d or d["hotwords"] is None:
        return None
    hw = d["hotwords"]
    if not isinstance(hw, dict):
        raise ContractError(f"{where}.hotwords must be an object, got {type(hw).__name__}")
    for name in ("static_atc", "static_airlines", "overlay"):
        _string_list_or_null(hw, name)
    _int_or_null(hw, "version")
    if "boost" in hw and hw["boost"] is not None:
        _float(hw, "boost")
    _str_or_null(hw, "overlay_id")
    _str_or_null(hw, "callsign")
    return hw


# --------------------------------------------------------------------------
# frames
# --------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Frame:
    """Base marker for anything encodable on the wire."""

    TYPE: ClassVar[str]

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {"v": CONTRACT_VERSION, "type": self.TYPE}
        # Null-valued fields are omitted from the wire (decoders treat a
        # missing field as null); keeps SetLocation's exactly-one-of rule
        # unambiguous on the wire.
        for f in fields(self):
            if f.name == "type":
                continue
            val = getattr(self, f.name)
            if val is not None:
                out[f.name] = val
        return out


@dataclass(frozen=True, slots=True)
class Event(Frame):
    """Daemon → UI frame."""


@dataclass(frozen=True, slots=True)
class Command(Frame):
    """UI → daemon frame."""


# -- events -----------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class TranscriptPartial(Event):
    """In-progress text for the current transmission (updates in place)."""

    TYPE: ClassVar[str] = "transcript.partial"
    id: str = ""
    utc_start: str = ""
    text: str = ""
    is_ownship: bool = False


@dataclass(frozen=True, slots=True)
class TranscriptFinal(Event):
    """Finalized message card; ``latency_ms`` is end-of-transmission → final."""

    TYPE: ClassVar[str] = "transcript.final"
    id: str = ""
    utc_start: str = ""
    text: str = ""
    is_ownship: bool = False
    latency_ms: int | None = None


@dataclass(frozen=True, slots=True)
class Status(Event):
    """RX badge / daemon state changes (``detail`` is human-readable)."""

    TYPE: ClassVar[str] = "status"
    state: str = ""
    detail: str = ""
    queue_depth: int | None = None
    queue_capacity: int | None = None
    queue_dropped: int | None = None
    gdl90_available: bool | None = None
    gdl90_traffic_count: int | None = None


@dataclass(frozen=True, slots=True)
class Diagnostics(Event):
    """Device errors, clipping warnings, restart notices (§9 privacy: level info)."""

    TYPE: ClassVar[str] = "diagnostics"
    level: str = "info"
    msg: str = ""


@dataclass(frozen=True, slots=True)
class State(Event):
    """Snapshot for UI (re)connect: settings + recent message buffer (§10).

    ``messages`` entries are message dicts shaped like ``transcript.final``
    payloads (``{id, utc_start, text, is_ownship, latency_ms}``).
    """

    TYPE: ClassVar[str] = "state"
    rx: str = ""
    version: str = ""
    settings: dict[str, Any] = field(default_factory=dict)
    messages: list[dict[str, Any]] = field(default_factory=list)
    queue_depth: int | None = None
    queue_capacity: int | None = None
    queue_dropped: int | None = None
    gdl90_available: bool | None = None
    gdl90_traffic_count: int | None = None
    #: Effective hotword stack snapshot for the Diagnostics tab (§8):
    #: ``{version, boost, overlay_id, static_atc, static_airlines, overlay,
    #: callsign}`` — validated by :func:`_hotwords_or_null`.
    hotwords: dict[str, Any] | None = None


@dataclass(frozen=True, slots=True)
class Ack(Event):
    """Confirmation that a command was applied (``error`` set when ``ok`` false)."""

    TYPE: ClassVar[str] = "ack"
    cmd: str = ""
    ok: bool = True
    error: str | None = None


# -- commands ---------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class SetLocation(Command):
    """Rebuild airport overlay (§8). Either an airport ``ident`` or lat/lon."""

    TYPE: ClassVar[str] = "set_location"
    ident: str | None = None
    lat: float | None = None
    lon: float | None = None


@dataclass(frozen=True, slots=True)
class SetHotwordRadius(Command):
    TYPE: ClassVar[str] = "set_hotword_radius"
    nm: float = 50.0


@dataclass(frozen=True, slots=True)
class SetSquelch(Command):
    TYPE: ClassVar[str] = "set_squelch"
    threshold: float = 0.0


@dataclass(frozen=True, slots=True)
class SetCallsign(Command):
    TYPE: ClassVar[str] = "set_callsign"
    tail: str = ""


@dataclass(frozen=True, slots=True)
class SetLogging(Command):
    TYPE: ClassVar[str] = "set_logging"
    enabled: bool = False


@dataclass(frozen=True, slots=True)
class SetFontSize(Command):
    TYPE: ClassVar[str] = "set_font_size"
    pt: int = 24


@dataclass(frozen=True, slots=True)
class Pause(Command):
    TYPE: ClassVar[str] = "pause"


@dataclass(frozen=True, slots=True)
class Resume(Command):
    TYPE: ClassVar[str] = "resume"


@dataclass(frozen=True, slots=True)
class GetState(Command):
    TYPE: ClassVar[str] = "get_state"


# --------------------------------------------------------------------------
# encode / decode
# --------------------------------------------------------------------------


def encode_frame(frame: Frame) -> str:
    """Serialize one frame to a single JSONL line (no trailing newline)."""
    return json.dumps(frame.to_dict(), ensure_ascii=False, separators=(",", ":"))


def decode_line(line: str) -> Event | Command:
    """Parse + validate one JSONL line into a typed frame.

    Raises :class:`ContractError` on any violation.
    """
    line = line.strip()
    if not line:
        raise ContractError("empty frame")
    try:
        d = json.loads(line)
    except json.JSONDecodeError as exc:
        raise ContractError(f"not valid JSON: {exc}") from exc
    if not isinstance(d, dict):
        raise ContractError(f"frame must be a JSON object, got {type(d).__name__}")

    v = d.get("v")
    if isinstance(v, bool) or not isinstance(v, int) or v != CONTRACT_VERSION:
        raise ContractError(f"unsupported contract version {v!r} (expected {CONTRACT_VERSION})")
    t = d.get("type")
    if not isinstance(t, str):
        raise ContractError("frame 'type' must be a string")

    if t in EVENT_TYPES:
        return _decode_event(t, d)
    if t in COMMAND_TYPES:
        return _decode_command(t, d)
    raise ContractError(f"unknown frame type '{t}'")


def _decode_event(t: str, d: dict[str, Any]) -> Event:
    if t == "transcript.partial":
        return TranscriptPartial(
            id=_str(d, "id", nonempty=True),
            utc_start=_utc(d, "utc_start"),
            text=_str(d, "text"),
            is_ownship=_bool(d, "is_ownship"),
        )
    if t == "transcript.final":
        return TranscriptFinal(
            id=_str(d, "id", nonempty=True),
            utc_start=_utc(d, "utc_start"),
            text=_str(d, "text"),
            is_ownship=_bool(d, "is_ownship"),
            latency_ms=_int_or_null(d, "latency_ms"),
        )
    if t == "status":
        state = _str(d, "state")
        if state not in RX_STATES:
            raise ContractError(f"status.state '{state}' not in {RX_STATES}")
        qd, qc, qdr = _decode_queue_fields(d, "status")
        return Status(
            state=state,
            detail=_str(d, "detail"),
            queue_depth=qd,
            queue_capacity=qc,
            queue_dropped=qdr,
        )
    if t == "diagnostics":
        level = _str(d, "level")
        if level not in DIAG_LEVELS:
            raise ContractError(f"diagnostics.level '{level}' not in {DIAG_LEVELS}")
        return Diagnostics(level=level, msg=_str(d, "msg"))
    if t == "state":
        rx = _str(d, "rx")
        if rx not in RX_STATES:
            raise ContractError(f"state.rx '{rx}' not in {RX_STATES}")
        qd, qc, qdr = _decode_queue_fields(d, "state")
        gdl90_available = _bool_or_null(d, "gdl90_available")
        gdl90_traffic_count = _int_or_null(d, "gdl90_traffic_count")
        if gdl90_traffic_count is not None and gdl90_traffic_count < 0:
            raise ContractError(
                f"state.gdl90_traffic_count must be >= 0, got {gdl90_traffic_count}"
            )
        return State(
            rx=rx,
            version=_str(d, "version"),
            settings=_dict(d, "settings"),
            messages=_list_of_dicts(d, "messages"),
            queue_depth=qd,
            queue_capacity=qc,
            queue_dropped=qdr,
            gdl90_available=gdl90_available,
            gdl90_traffic_count=gdl90_traffic_count,
            hotwords=_hotwords_or_null(d, "state"),
        )
    if t == "ack":
        cmd = _str(d, "cmd", nonempty=True)
        if cmd not in COMMAND_TYPES:
            raise ContractError(f"ack.cmd '{cmd}' is not a known command")
        err = d.get("error")
        if err is not None and not isinstance(err, str):
            raise ContractError("ack.error must be a string or null")
        return Ack(cmd=cmd, ok=_bool(d, "ok"), error=err)
    raise ContractError(f"unknown event type '{t}'")  # unreachable


def _decode_queue_fields(
    d: dict[str, Any], frame_type: str
) -> tuple[int | None, int | None, int | None]:
    qd = _int_or_null(d, "queue_depth")
    qc = _int_or_null(d, "queue_capacity")
    qdr = _int_or_null(d, "queue_dropped")
    if qd is not None and qd < 0:
        raise ContractError(f"{frame_type}.queue_depth must be >= 0, got {qd}")
    if qc is not None and qc <= 0:
        raise ContractError(f"{frame_type}.queue_capacity must be > 0, got {qc}")
    if qdr is not None and qdr < 0:
        raise ContractError(f"{frame_type}.queue_dropped must be >= 0, got {qdr}")
    return qd, qc, qdr


def _decode_command(t: str, d: dict[str, Any]) -> Command:
    if t == "set_location":
        has_ident = "ident" in d
        has_geo = "lat" in d or "lon" in d
        if has_ident == has_geo:
            raise ContractError("set_location needs exactly one of: ident | (lat+lon)")
        if has_ident:
            return SetLocation(ident=_str(d, "ident", nonempty=True))
        lat = _float(d, "lat")
        lon = _float(d, "lon")
        if not (-90.0 <= lat <= 90.0) or not (-180.0 <= lon <= 180.0):
            raise ContractError(f"set_location coords out of range: ({lat}, {lon})")
        return SetLocation(lat=lat, lon=lon)
    if t == "set_hotword_radius":
        nm = _float(d, "nm")
        if nm <= 0:
            raise ContractError(f"set_hotword_radius.nm must be > 0, got {nm}")
        return SetHotwordRadius(nm=nm)
    if t == "set_squelch":
        threshold = _float(d, "threshold")
        if threshold < 0:
            raise ContractError(f"set_squelch.threshold must be >= 0, got {threshold}")
        return SetSquelch(threshold=threshold)
    if t == "set_callsign":
        return SetCallsign(tail=_str(d, "tail", nonempty=True))
    if t == "set_logging":
        return SetLogging(enabled=_bool(d, "enabled"))
    if t == "set_font_size":
        pt = _int(d, "pt")
        if pt <= 0:
            raise ContractError(f"set_font_size.pt must be > 0, got {pt}")
        return SetFontSize(pt=pt)
    if t in ("pause", "resume", "get_state"):
        return {"pause": Pause, "resume": Resume, "get_state": GetState}[t]()
    raise ContractError(f"unknown command type '{t}'")  # unreachable
