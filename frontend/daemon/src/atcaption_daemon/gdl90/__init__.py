"""GDL 90 UDP receiver, HDLC/CRC-16 codec, extensible message registry, and traffic table (P4.5).

Pure stdlib (§12.4).
"""

from __future__ import annotations

from atcaption_daemon.gdl90.framing import (
    GDL90_ESCAPE,
    GDL90_FLAG,
    encode_frame,
    gdl90_crc,
    iter_frames,
)
from atcaption_daemon.gdl90.messages import (
    DEFAULT_REGISTRY,
    MSG_FISB_UPLINK,
    MSG_GEO_ALT,
    MSG_HEARTBEAT,
    MSG_OWNSHIP,
    MSG_TRAFFIC,
    Gdl90GeoAlt,
    Gdl90Heartbeat,
    Gdl90Message,
    Gdl90Parser,
    Gdl90ParserRegistry,
    Gdl90Report,
    encode_geo_alt,
    encode_heartbeat,
    encode_report,
    parse_geo_alt,
    parse_heartbeat,
    parse_message,
    parse_report,
)
from atcaption_daemon.gdl90.source import (
    DEFAULT_GDL90_HOST,
    DEFAULT_GDL90_PORT,
    DEFAULT_GDL90_STALE_SEC,
    Gdl90Source,
    parse_gdl90_addr,
)
from atcaption_daemon.gdl90.traffic import (
    DEFAULT_MAX_AIRCRAFT,
    DEFAULT_TRAFFIC_RADIUS_NM,
    DEFAULT_TRAFFIC_TTL_SEC,
    Gdl90TrafficTable,
    TrafficEntry,
)

__all__ = [
    "DEFAULT_GDL90_HOST",
    "DEFAULT_GDL90_PORT",
    "DEFAULT_GDL90_STALE_SEC",
    "DEFAULT_MAX_AIRCRAFT",
    "DEFAULT_REGISTRY",
    "DEFAULT_TRAFFIC_RADIUS_NM",
    "DEFAULT_TRAFFIC_TTL_SEC",
    "GDL90_ESCAPE",
    "GDL90_FLAG",
    "Gdl90GeoAlt",
    "Gdl90Heartbeat",
    "Gdl90Message",
    "Gdl90Parser",
    "Gdl90ParserRegistry",
    "Gdl90Report",
    "Gdl90Source",
    "Gdl90TrafficTable",
    "MSG_FISB_UPLINK",
    "MSG_GEO_ALT",
    "MSG_HEARTBEAT",
    "MSG_OWNSHIP",
    "MSG_TRAFFIC",
    "TrafficEntry",
    "encode_frame",
    "encode_geo_alt",
    "encode_heartbeat",
    "encode_report",
    "gdl90_crc",
    "iter_frames",
    "parse_gdl90_addr",
    "parse_geo_alt",
    "parse_heartbeat",
    "parse_message",
    "parse_report",
]
