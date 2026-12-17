"""GDL 90 message dataclasses, codecs, and extensible parser registry.

Supports Heartbeat (``0x00``), Ownship Report (``0x0A``), Ownship Geometric
Altitude (``0x0B``), and Traffic Report (``0x14``) out of the box via
:data:`DEFAULT_REGISTRY`. Additional message IDs (e.g. FIS-B ``0x07`` or
vendor AHRS/ForeFlight ``0x65``) can be plugged in via
:meth:`Gdl90ParserRegistry.register` without modifying framing or transport code.

Pure stdlib (§12.4).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable, Protocol, runtime_checkable

__all__ = [
    "DEFAULT_REGISTRY",
    "Gdl90GeoAlt",
    "Gdl90Heartbeat",
    "Gdl90Message",
    "Gdl90Parser",
    "Gdl90ParserRegistry",
    "Gdl90Report",
    "MSG_FISB_UPLINK",
    "MSG_GEO_ALT",
    "MSG_HEARTBEAT",
    "MSG_OWNSHIP",
    "MSG_TRAFFIC",
    "encode_geo_alt",
    "encode_heartbeat",
    "encode_report",
    "parse_geo_alt",
    "parse_heartbeat",
    "parse_message",
    "parse_report",
]

MSG_HEARTBEAT = 0x00
MSG_FISB_UPLINK = 0x07
MSG_OWNSHIP = 0x0A
MSG_GEO_ALT = 0x0B
MSG_TRAFFIC = 0x14

_LATLON_RESOLUTION = 180.0 / float(1 << 23)

Gdl90Parser = Callable[[bytes], Any | None]


@runtime_checkable
class Gdl90Message(Protocol):
    """Protocol satisfied by all decoded GDL 90 message objects."""

    @property
    def msg_id(self) -> int: ...


@dataclass(frozen=True, slots=True)
class Gdl90Heartbeat:
    """GDL 90 Heartbeat (``0x00``, 7 bytes)."""

    gps_valid: bool
    utc_ok: bool
    timestamp_sec: int
    status1: int
    status2: int

    @property
    def msg_id(self) -> int:
        return MSG_HEARTBEAT


@dataclass(frozen=True, slots=True)
class Gdl90Report:
    """GDL 90 Ownship (``0x0A``) or Traffic (``0x14``) Report (28 bytes)."""

    msg_id: int
    icao: str
    lat: float
    lon: float
    alt_ft: int | None
    airborne: bool
    nic: int
    nacp: int
    emitter_category: int
    callsign: str


@dataclass(frozen=True, slots=True)
class Gdl90GeoAlt:
    """GDL 90 Ownship Geometric Altitude (``0x0B``, 5 bytes)."""

    alt_ft: int
    warning: bool
    vfom_m: int

    @property
    def msg_id(self) -> int:
        return MSG_GEO_ALT


def _decode_signed_24(b0: int, b1: int, b2: int) -> int:
    val = (b0 << 16) | (b1 << 8) | b2
    if val & 0x800000:
        val -= 0x1000000
    return val


def _encode_signed_24(val: int) -> bytes:
    if val < 0:
        val += 0x1000000
    val &= 0xFFFFFF
    return bytes(((val >> 16) & 0xFF, (val >> 8) & 0xFF, val & 0xFF))


def parse_heartbeat(payload: bytes) -> Gdl90Heartbeat | None:
    if len(payload) < 7 or payload[0] != MSG_HEARTBEAT:
        return None
    status1 = payload[1]
    status2 = payload[2]
    ts = ((status2 & 0x80) << 9) | payload[3] | (payload[4] << 8)
    return Gdl90Heartbeat(
        gps_valid=bool(status1 & 0x80),
        utc_ok=bool(status2 & 0x01),
        timestamp_sec=ts,
        status1=status1,
        status2=status2,
    )


def encode_heartbeat(
    *,
    gps_valid: bool = True,
    utc_ok: bool = True,
    timestamp_sec: int = 0,
    uat_init: bool = True,
) -> bytes:
    status1 = (0x80 if gps_valid else 0) | (0x01 if uat_init else 0)
    ts = int(timestamp_sec) & 0x1FFFF
    status2 = (0x80 if (ts & 0x10000) else 0) | (0x01 if utc_ok else 0)
    return bytes(
        (
            MSG_HEARTBEAT,
            status1,
            status2,
            ts & 0xFF,
            (ts >> 8) & 0xFF,
            0x00,
            0x00,
        )
    )


def parse_report(payload: bytes) -> Gdl90Report | None:
    if len(payload) < 28 or payload[0] not in (MSG_OWNSHIP, MSG_TRAFFIC):
        return None
    icao = f"{payload[2]:02X}{payload[3]:02X}{payload[4]:02X}"
    lat = _decode_signed_24(payload[5], payload[6], payload[7]) * _LATLON_RESOLUTION
    lon = _decode_signed_24(payload[8], payload[9], payload[10]) * _LATLON_RESOLUTION
    alt_raw = (payload[11] << 4) | (payload[12] >> 4)
    alt_ft = None if alt_raw == 0xFFF else (alt_raw * 25 - 1000)
    airborne = bool(payload[12] & 0x08)
    nic = (payload[13] >> 4) & 0x0F
    nacp = payload[13] & 0x0F
    emitter = payload[18]
    raw_cs = (
        payload[19:27].decode("ascii", errors="ignore").replace("\x00", " ").strip().upper()
    )
    return Gdl90Report(
        msg_id=payload[0],
        icao=icao,
        lat=lat,
        lon=lon,
        alt_ft=alt_ft,
        airborne=airborne,
        nic=nic,
        nacp=nacp,
        emitter_category=emitter,
        callsign=raw_cs,
    )


def encode_report(
    msg_id: int,
    *,
    icao: str = "A00001",
    lat: float,
    lon: float,
    alt_ft: int | None = None,
    nic: int = 8,
    nacp: int = 9,
    callsign: str = "",
    airborne: bool = True,
    emitter_category: int = 1,
) -> bytes:
    if msg_id not in (MSG_OWNSHIP, MSG_TRAFFIC):
        raise ValueError(f"unsupported report msg_id: {msg_id:#x}")
    icao_clean = icao.strip().upper().rjust(6, "0")[:6]
    icao_bytes = bytes.fromhex(icao_clean)
    lat_i = max(-0x800000, min(0x7FFFFF, round(lat / _LATLON_RESOLUTION)))
    lon_i = max(-0x800000, min(0x7FFFFF, round(lon / _LATLON_RESOLUTION)))
    if alt_ft is None:
        alt_raw = 0xFFF
    else:
        alt_raw = max(0, min(0xFFE, round((alt_ft + 1000) / 25.0)))
    misc = 0x08 if airborne else 0x00
    b11 = (alt_raw >> 4) & 0xFF
    b12 = ((alt_raw & 0x0F) << 4) | misc
    b13 = ((nic & 0x0F) << 4) | (nacp & 0x0F)
    cs_ascii = callsign.strip().upper().encode("ascii", errors="ignore")[:8].ljust(8, b" ")
    buf = bytearray(28)
    buf[0] = msg_id
    buf[1] = 0x00
    buf[2:5] = icao_bytes
    buf[5:8] = _encode_signed_24(lat_i)
    buf[8:11] = _encode_signed_24(lon_i)
    buf[11] = b11
    buf[12] = b12
    buf[13] = b13
    buf[18] = emitter_category & 0xFF
    buf[19:27] = cs_ascii
    buf[27] = 0x00
    return bytes(buf)


def parse_geo_alt(payload: bytes) -> Gdl90GeoAlt | None:
    if len(payload) < 5 or payload[0] != MSG_GEO_ALT:
        return None
    raw_alt = (payload[1] << 8) | payload[2]
    if raw_alt & 0x8000:
        raw_alt -= 0x10000
    warning = bool(payload[3] & 0x80)
    vfom_m = ((payload[3] & 0x7F) << 8) | payload[4]
    return Gdl90GeoAlt(alt_ft=raw_alt * 5, warning=warning, vfom_m=vfom_m)


def encode_geo_alt(
    *,
    alt_ft: int,
    warning: bool = False,
    vfom_m: int = 10,
) -> bytes:
    raw = max(-0x8000, min(0x7FFF, round(alt_ft / 5.0)))
    if raw < 0:
        raw += 0x10000
    v = max(0, min(0x7FFF, int(vfom_m)))
    b3 = ((v >> 8) & 0x7F) | (0x80 if warning else 0)
    return bytes((MSG_GEO_ALT, (raw >> 8) & 0xFF, raw & 0xFF, b3, v & 0xFF))


class Gdl90ParserRegistry:
    """Dispatch table mapping GDL 90 message IDs to payload decoders."""

    def __init__(self, parsers: dict[int, Gdl90Parser] | None = None) -> None:
        self._parsers: dict[int, Gdl90Parser] = dict(parsers or {})

    def register(self, msg_id: int, parser: Gdl90Parser) -> None:
        if not (0 <= msg_id <= 0xFF):
            raise ValueError(f"msg_id must fit in a byte (0..255), got {msg_id}")
        self._parsers[int(msg_id)] = parser

    def unregister(self, msg_id: int) -> None:
        self._parsers.pop(int(msg_id), None)

    def registered_ids(self) -> frozenset[int]:
        return frozenset(self._parsers)

    def parse(self, payload: bytes) -> Any | None:
        if not payload:
            return None
        parser = self._parsers.get(payload[0])
        if parser is None:
            return None
        return parser(payload)

    def copy(self) -> Gdl90ParserRegistry:
        return Gdl90ParserRegistry(self._parsers)


DEFAULT_REGISTRY = Gdl90ParserRegistry(
    {
        MSG_HEARTBEAT: parse_heartbeat,
        MSG_OWNSHIP: parse_report,
        MSG_GEO_ALT: parse_geo_alt,
        MSG_TRAFFIC: parse_report,
    }
)


def parse_message(
    payload: bytes, *, registry: Gdl90ParserRegistry = DEFAULT_REGISTRY
) -> Any | None:
    """Decode one CRC-verified payload using *registry* (unregistered IDs -> None)."""
    return registry.parse(payload)
