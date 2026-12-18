"""P4.5 tests: GDL 90 framing, CRC-16, codecs, extensible registry, traffic table,
UDP listener, and paced ADS-B JSON replayer.
"""

from __future__ import annotations

import json
import socket
import sys
from dataclasses import dataclass
from pathlib import Path

import pytest

from atcaption_daemon.gdl90 import (
    DEFAULT_REGISTRY,
    GDL90_ESCAPE,
    GDL90_FLAG,
    MSG_FISB_UPLINK,
    MSG_GEO_ALT,
    MSG_HEARTBEAT,
    MSG_OWNSHIP,
    MSG_TRAFFIC,
    Gdl90ParserRegistry,
    Gdl90Source,
    Gdl90TrafficTable,
    encode_frame,
    encode_geo_alt,
    encode_heartbeat,
    encode_report,
    gdl90_crc,
    iter_frames,
    parse_gdl90_addr,
    parse_message,
)
from test_ipc_server import wait_until

REPO_ROOT = Path(__file__).resolve().parents[3]
TOOLS_DIR = REPO_ROOT / "frontend" / "tools"


# ---------------------------------------------------------------------------
# HDLC framing & FAA GDL 90 Rev A §2.2.3 CRC-16 test vector
# ---------------------------------------------------------------------------


def test_faa_heartbeat_crc_vector():
    payload = bytes([0x00, 0x81, 0x41, 0xDB, 0xD0, 0x08, 0x02])
    assert gdl90_crc(payload) == 0x8BB3
    frame = encode_frame(payload)
    assert frame == bytes([0x7E, 0x00, 0x81, 0x41, 0xDB, 0xD0, 0x08, 0x02, 0xB3, 0x8B, 0x7E])
    assert list(iter_frames(frame)) == [payload]


def test_hdlc_byte_stuffing_and_multi_frame_datagram():
    # Payload includes literal 0x7E and 0x7D bytes to force escaping.
    p1 = bytes([MSG_TRAFFIC, 0x7E, 0x7D, 0x11, 0x22])
    p2 = encode_heartbeat(gps_valid=True, utc_ok=True, timestamp_sec=12345)
    f1 = encode_frame(p1)
    f2 = encode_frame(p2)
    assert GDL90_ESCAPE in f1[1:-1]
    assert GDL90_FLAG not in f1[1:-1]

    # Concatenate back-to-back in a single UDP datagram with leading garbage.
    datagram = b"\x01\x02" + f1 + f2 + b"\x7e\xde\xad"
    assert list(iter_frames(datagram)) == [p1, p2]


def test_corrupt_crc_and_dangling_escape_ignored():
    good = bytearray(encode_frame(encode_heartbeat(gps_valid=True)))
    bad_crc = bytearray(good)
    bad_crc[3] ^= 0xFF
    dangling = bytes([GDL90_FLAG, 0x00, GDL90_ESCAPE, GDL90_FLAG])
    short_seg = bytes([GDL90_FLAG, 0x00, 0x01, GDL90_FLAG])

    assert list(iter_frames(bytes(bad_crc))) == []
    assert list(iter_frames(dangling)) == []
    assert list(iter_frames(short_seg)) == []
    assert list(iter_frames(bytes(bad_crc) + bytes(good))) == [
        encode_heartbeat(gps_valid=True)
    ]


# ---------------------------------------------------------------------------
# message codecs + extensible parser registry
# ---------------------------------------------------------------------------


def test_heartbeat_roundtrip_and_ms_timestamp():
    payload = encode_heartbeat(gps_valid=True, utc_ok=False, timestamp_sec=70000)
    hb = parse_message(payload)
    assert hb is not None
    assert hb.msg_id == MSG_HEARTBEAT
    assert hb.gps_valid is True
    assert hb.utc_ok is False
    assert hb.timestamp_sec == 70000


def test_ownship_and_traffic_report_roundtrip():
    own_payload = encode_report(
        MSG_OWNSHIP,
        icao="a6c301",
        lat=37.0817,
        lon=-121.5969,
        alt_ft=1550,
        nic=9,
        nacp=10,
        callsign="N532SL",
        airborne=True,
    )
    own = parse_message(own_payload)
    assert own is not None
    assert own.msg_id == MSG_OWNSHIP
    assert own.icao == "A6C301"
    assert abs(own.lat - 37.0817) < 1e-4
    assert abs(own.lon - (-121.5969)) < 1e-4
    assert own.alt_ft == 1550
    assert own.nic == 9 and own.nacp == 10
    assert own.callsign == "N532SL"
    assert own.airborne is True

    tf_payload = encode_report(
        MSG_TRAFFIC,
        icao="A80B1C",
        lat=37.10,
        lon=-121.62,
        alt_ft=None,  # 0xFFF unavailable
        callsign="N61696",
        airborne=False,
    )
    tf = parse_message(tf_payload)
    assert tf is not None
    assert tf.msg_id == MSG_TRAFFIC
    assert tf.alt_ft is None
    assert tf.callsign == "N61696"
    assert tf.airborne is False


def test_geo_alt_roundtrip_and_fisb_ignored():
    payload = encode_geo_alt(alt_ft=2450, warning=True, vfom_m=32)
    geo = parse_message(payload)
    assert geo is not None
    assert geo.msg_id == MSG_GEO_ALT
    assert geo.alt_ft == 2450 and geo.warning is True and geo.vfom_m == 32

    fisb = bytes([MSG_FISB_UPLINK, 0x01, 0x02, 0x03])
    assert parse_message(fisb) is None


def test_custom_parser_registry_and_on_message_extensibility():
    @dataclass(frozen=True)
    class ForeFlightId:
        msg_id: int
        name: str

    reg = DEFAULT_REGISTRY.copy()
    reg.register(
        0x65,
        lambda p: ForeFlightId(msg_id=0x65, name=p[2:].decode("ascii", "ignore").strip()),
    )
    assert 0x65 in reg.registered_ids()
    assert 0x65 not in DEFAULT_REGISTRY.registered_ids()

    seen: list[object] = []
    src = Gdl90Source(passive=True, registry=reg, on_message=seen.append)
    datagram = encode_frame(encode_heartbeat(gps_valid=True)) + encode_frame(
        b"\x65\x00Stratux "
    )
    count = src.feed_datagram(datagram, now=10.0)
    assert count == 2
    assert len(seen) == 2
    assert isinstance(seen[1], ForeFlightId) and seen[1].name == "Stratux"


def test_parse_gdl90_addr():
    assert parse_gdl90_addr("off") is None
    assert parse_gdl90_addr("NONE") is None
    assert parse_gdl90_addr("") is None
    assert parse_gdl90_addr("127.0.0.1:4000") == ("127.0.0.1", 4000)
    assert parse_gdl90_addr(":4000") == ("0.0.0.0", 4000)
    for bad in ("4000", "127.0.0.1:notaport", "127.0.0.1:70000"):
        with pytest.raises(ValueError):
            parse_gdl90_addr(bad)


# ---------------------------------------------------------------------------
# traffic table filtering, TTL expiry, sorting, ownship exclusion
# ---------------------------------------------------------------------------


def test_traffic_table_radius_ttl_sort_and_ownship_exclusion():
    table = Gdl90TrafficTable(ttl_sec=10.0, max_radius_nm=15.0, max_aircraft=2)
    own = (37.0817, -121.5969)  # E16

    table.update(
        parse_message(
            encode_report(MSG_TRAFFIC, icao="111111", lat=37.0817, lon=-121.5969, callsign="N532SL")
        ),
        now=100.0,
    )
    table.update(
        parse_message(
            encode_report(MSG_TRAFFIC, icao="222222", lat=37.1817, lon=-121.5969, callsign="N61696")  # 6 nm
        ),
        now=100.0,
    )
    table.update(
        parse_message(
            encode_report(MSG_TRAFFIC, icao="333333", lat=37.1150, lon=-121.5969, callsign="N25AC")  # 2 nm
        ),
        now=100.0,
    )
    table.update(
        parse_message(
            encode_report(MSG_TRAFFIC, icao="444444", lat=37.2500, lon=-121.5969, callsign="N777XX")  # 10 nm
        ),
        now=100.0,
    )
    table.update(
        parse_message(
            encode_report(MSG_TRAFFIC, icao="555555", lat=37.5000, lon=-121.5969, callsign="N999FF")  # 25 nm
        ),
        now=100.0,
    )

    tails = table.active_callsigns(ownship_pos=own, ownship_callsign="N532SL", now=105.0)
    # Closest 2 excluding ownship & >15 nm targets.
    assert tails == ("N25AC", "N61696")

    # After TTL (10 s) all entries expire.
    assert table.active_callsigns(ownship_pos=own, ownship_callsign="N532SL", now=111.0) == ()


# ---------------------------------------------------------------------------
# real loopback UDP listener + replay_gdl90.py
# ---------------------------------------------------------------------------


def test_udp_listener_receives_heartbeat_ownship_traffic_and_fisb():
    fixes = []
    statuses = []
    src = Gdl90Source(
        host="127.0.0.1",
        port=0,
        on_fix=fixes.append,
        on_status=statuses.append,
    )
    src.start()
    try:
        port = src.bound_port
        assert port is not None and port > 0
        tx = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            pkt = (
                encode_frame(encode_heartbeat(gps_valid=True, utc_ok=True, timestamp_sec=100))
                + encode_frame(bytes([MSG_FISB_UPLINK, 0x01, 0x02, 0x03]))
                + encode_frame(encode_report(MSG_OWNSHIP, icao="F00001", lat=37.0817, lon=-121.5969))
                + encode_frame(encode_report(MSG_TRAFFIC, icao="A80B1C", lat=37.09, lon=-121.60, callsign="N61696"))
            )
            tx.sendto(pkt, ("127.0.0.1", port))
        finally:
            tx.close()

        assert wait_until(lambda: src.available and len(fixes) >= 1, timeout=3.0)
        assert "active" in statuses
        assert fixes[-1].valid is True
        assert "N61696" in src.active_callsigns()
    finally:
        src.close()


def test_replay_gdl90_streams_valid_packets_at_pacing(tmp_path):
    if str(TOOLS_DIR) not in sys.path:
        sys.path.insert(0, str(TOOLS_DIR))
    import replay_gdl90  # noqa: PLC0415

    trace = {
        "center": {"lat": 37.0817, "lon": -121.5969},
        "utc_start": "2026-12-14T19:00:00Z",
        "utc_end": "2026-12-14T19:00:03Z",
        "aircraft": [
            {
                "icao": "A80B1C",
                "reg": "N61696",
                "flights": ["N61696"],
                "points": [[replay_gdl90.parse_utc_epoch("2026-12-14T19:00:00Z"), 37.09, -121.60, 1200, 1.0]],
            },
            {
                "icao": "A25528",
                "reg": "N25AC",
                "flights": ["N25AC"],
                "points": [[replay_gdl90.parse_utc_epoch("2026-12-14T19:00:00Z"), 37.085, -121.59, 900, 0.5]],
            },
        ],
    }
    json_path = tmp_path / "trace.json"
    json_path.write_text(json.dumps(trace), encoding="utf-8")

    src = Gdl90Source(host="127.0.0.1", port=0)
    src.start()
    try:
        assert src.bound_port is not None
        pkts = replay_gdl90.stream_adsb_trace(
            adsb_path=json_path,
            addr=("127.0.0.1", src.bound_port),
            pacing=20.0,
            duration_sec=2.0,
        )
        assert pkts >= 1
        assert wait_until(lambda: src.available and set(src.active_callsigns()) == {"N61696", "N25AC"}, timeout=3.0)
    finally:
        src.close()


def test_replay_gdl90_trace_tolerates_junk_fields(tmp_path):
    """P4.1 finding (2026-12-17): real KPAO traces carry non-numeric altitude
    strings ('ground') and occasionally unparseable points — ``load_adsb_trace``
    must fail open (skip bad points, None-ify bad alts), never crash the
    replayer (§8 sensor resilience: a broken sensor stream must not stop the
    session)."""
    if str(TOOLS_DIR) not in sys.path:
        sys.path.insert(0, str(TOOLS_DIR))
    import replay_gdl90  # noqa: PLC0415

    t0 = replay_gdl90.parse_utc_epoch("2026-12-07T17:00:00Z")
    trace = {
        "center": {"lat": 37.46, "lon": -122.11},
        "utc_start": "2026-12-07T17:00:00Z",
        "aircraft": [
            {
                "icao": "A00001",
                "reg": "N1",
                "flights": ["N1"],
                "points": [
                    [t0, 37.5, -122.1, "ground", 1.0],  # junk altitude → None
                    ["junk", 37.51, -122.11, 1000],  # unpositionable → skipped
                    [t0 + 1, 37.52, -122.12, 2500],  # fine
                ],
            },
        ],
    }
    json_path = tmp_path / "trace.json"
    json_path.write_text(json.dumps(trace), encoding="utf-8")

    src = Gdl90Source(host="127.0.0.1", port=0)
    src.start()
    try:
        assert src.bound_port is not None
        pkts = replay_gdl90.stream_adsb_trace(
            adsb_path=json_path,
            addr=("127.0.0.1", src.bound_port),
            pacing=20.0,
            duration_sec=2.0,
        )
        assert pkts >= 1
        assert wait_until(lambda: src.available and "N1" in src.active_callsigns(), timeout=3.0)
    finally:
        src.close()
