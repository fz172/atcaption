"""P1.13 — NMEA parsing, fix validity, and the overlay churn rule (§8).

Includes literal *recorded-format* sentences (the canonical NMEA example and
companions with verified checksums), checksum rejection, coordinate math,
haversine distances, the ``radius − 5 nm`` rebuild threshold (decided
2026-12-11), and the simulated-feed plumbing (ListNmeaFeed/FileNmeaFeed +
GpsSource.pump) that the runtime tests drive.
"""

from __future__ import annotations

import math
from pathlib import Path

import pytest

from atcaption_daemon.gps import (
    GpsError,
    GpsFix,
    GpsSource,
    FileNmeaFeed,
    ListNmeaFeed,
    SerialNmeaFeed,
    gps_rebuild_threshold_nm,
    haversine_nm,
    overlay_rebuild_needed,
    parse_sentence,
    verify_checksum,
)
from test_ipc_server import wait_until

# The canonical published NMEA example (checksum verified: *47).
RECORDED_GGA = "$GPGGA,123519,4807.038,N,01131.000,E,1,08,0.9,545.4,M,46.9,M,,*47"
RECORDED_RMC = "$GPRMC,123519,A,4807.038,N,01131.000,E,022.4,084.4,230394,000.0,E,*56"


# ---------------------------------------------------------------------------
# sentence builders (checksum-correct, ddmm.mmmm format)
# ---------------------------------------------------------------------------


def nmea_line(body: str) -> str:
    cs = 0
    for b in body.encode("utf-8"):
        cs ^= b
    return f"${body}*{cs:02X}"


def _split_coord(deg: float, digits: int) -> tuple[str, str]:
    if digits == 2:  # latitude
        hemi = "N" if deg >= 0 else "S"
    else:  # longitude
        hemi = "E" if deg >= 0 else "W"
    a = abs(deg)
    d = int(a)
    m = (a - d) * 60.0
    return f"{d:0{digits}d}{m:06.3f}", hemi


def gga_line(lat: float, lon: float, *, quality: int = 1, sats: int = 8, time: str = "123519") -> str:
    la, nh = _split_coord(lat, 2)
    lo, ew = _split_coord(lon, 3)
    return nmea_line(f"GPGGA,{time},{la},{nh},{lo},{ew},{quality},{sats:02d},0.9,545.4,M,46.9,M,,")


def rmc_line(lat: float, lon: float, *, status: str = "A", time: str = "123519") -> str:
    la, nh = _split_coord(lat, 2)
    lo, ew = _split_coord(lon, 3)
    return nmea_line(f"GPRMC,{time},{status},{la},{nh},{lo},{ew},022.4,084.4,230394,000.0,E,")


# ---------------------------------------------------------------------------
# parsing
# ---------------------------------------------------------------------------


def test_recorded_sentences_parse():
    from atcaption_daemon.gps import GgaFix, RmcFix

    g = parse_sentence(RECORDED_GGA)
    assert isinstance(g, GgaFix)
    assert g.time_utc == "123519"
    assert g.lat == pytest.approx(48 + 7.038 / 60, abs=1e-6)
    assert g.lon == pytest.approx(11 + 31.0 / 60, abs=1e-6)
    assert g.quality == 1 and g.num_sats == 8
    assert g.hdop == pytest.approx(0.9)
    assert g.alt_m == pytest.approx(545.4)

    r = parse_sentence(RECORDED_RMC)
    assert isinstance(r, RmcFix)
    assert r.status == "A"
    assert r.speed_kt == pytest.approx(22.4)
    assert r.course == pytest.approx(84.4)
    assert r.date == "230394"


def test_checksum_rejects_corruption():
    broken = RECORDED_GGA[:-3] + ("00" if not RECORDED_GGA.endswith("*00") else "01")
    assert parse_sentence(broken) is None
    assert parse_sentence(RECORDED_GGA.replace("*47", "*48")) is None
    assert parse_sentence(RECORDED_GGA.split("*")[0]) is None  # no checksum at all
    assert parse_sentence("") is None
    assert parse_sentence("garbage") is None
    assert verify_checksum("GPGGA,123", "47") is False


def test_field_count_and_format_garbage_rejected():
    assert parse_sentence(nmea_line("GPGGA,123519")) is None  # too few fields
    assert parse_sentence(nmea_line("GPGGA,123519,4807.038,Q,01131.000,E,1,08,0.9,545.4,M,46.9,M,,")) is None  # bad hemi
    assert parse_sentence(nmea_line("GPGGA,123519,4861.000,N,01131.000,E,1,08,0.9,545.4,M,46.9,M,,")) is None  # minutes ≥ 60
    assert parse_sentence(nmea_line("GPGGA,123519,-4807.038,N,01131.000,E,1,08,0.9,545.4,M,46.9,M,,")) is None  # signed input
    assert parse_sentence(nmea_line("GPGGA,123519,4807.038,N,01131.000,E,x,08,0.9,545.4,M,46.9,M,,")) is None  # non-int quality


def test_other_sentence_types_ignored():
    vtg = nmea_line("GPVTG,084.4,T,088.9,M,022.4,N,041.5,K,A")
    assert parse_sentence(vtg) is None


def test_talker_variants_accepted():
    gga_body = "GGA,123519,4807.038,N,01131.000,E,1,08,0.9,545.4,M,46.9,M,,"
    assert parse_sentence(nmea_line(gga_body)) is not None  # no talker prefix
    assert parse_sentence(nmea_line("GN" + gga_body)) is not None  # multi-constellation
    rmc_body = "RMC,123519,A,4807.038,N,01131.000,E,022.4,084.4,230394,000.0,E,"
    assert parse_sentence(nmea_line("GL" + rmc_body)) is not None  # GLONASS talker


def test_coord_helper_edge_cases():
    from atcaption_daemon.gps import _coord

    assert _coord("4807.038", "N") == pytest.approx(48.11730, abs=1e-5)
    assert _coord("4807.038", "S") == pytest.approx(-48.11730, abs=1e-5)
    assert _coord("01131.000", "W") == pytest.approx(-11.51667, abs=1e-5)
    assert _coord("", "N") is None
    assert _coord("4807.038", "") is None
    assert _coord("notanumber", "N") is None


# ---------------------------------------------------------------------------
# fix validity (§8 "accurate location")
# ---------------------------------------------------------------------------


def test_fix_validity_matrix():
    base = dict(lat=48.1173, lon=11.5167, num_sats=8)
    assert GpsFix(quality=1, **base).valid  # no RMC seen → GGA quality alone
    assert GpsFix(quality=1, rmc_ok=True, **base).valid
    assert not GpsFix(quality=1, rmc_ok=False, **base).valid  # RMC V vetoes
    assert not GpsFix(quality=0, **base).valid  # no fix
    assert not GpsFix(lat=0.0, lon=0.0, quality=1, num_sats=4).valid  # null island
    assert not GpsFix(lat=95.0, lon=11.0, quality=1, num_sats=4).valid  # out of range
    assert not GpsFix(lat=float("nan"), lon=11.0, quality=1, num_sats=4).valid


def test_source_merges_gga_and_rmc():
    fixes: list[GpsFix] = []
    feed = ListNmeaFeed()
    src = GpsSource(feed=feed, on_fix=fixes.append)
    feed.extend([gga_line(48.1173, 11.5167)])
    src.pump()
    assert len(fixes) == 1 and fixes[0].valid and fixes[0].rmc_ok is None
    feed.extend([rmc_line(48.1173, 11.5167, status="V")])
    src.pump()
    assert fixes[-1].rmc_ok is False and not fixes[-1].valid  # veto kicks in
    assert src.current_fix() is not None and not src.current_fix().valid
    feed.extend([rmc_line(48.1173, 11.5167, status="A")])
    src.pump()
    assert fixes[-1].valid
    assert src.fixes_seen == 3


def test_source_requires_device_or_feed():
    with pytest.raises(GpsError):
        GpsSource()


def test_serial_feed_missing_device_raises():
    feed = SerialNmeaFeed("/nonexistent/ttyGPS0", baud=9600)
    with pytest.raises(GpsError, match="cannot open"):
        feed.open()


def test_serial_feed_over_a_real_pty():
    """The whole serial mechanism (os.open + termios raw/baud + select + the
    reader thread) on a real device node — openpty is stdlib on macOS and
    Linux, so CI covers the production path, not just the simulated feeds."""
    import os

    master, slave = os.openpty()
    dev = os.ttyname(slave)
    fixes = []
    src = GpsSource(device=dev, baud=9600, on_fix=fixes.append)
    src.start()
    try:
        os.write(master, (gga_line(48.1173, 11.5167) + "\r\n").encode())
        assert wait_until(lambda: len(fixes) >= 1, timeout=5.0), "no fix over the pty"
        assert fixes[0].valid
        assert fixes[0].lat == pytest.approx(48.1173, abs=1e-4)
    finally:
        src.close()
        os.close(master)
        os.close(slave)


def test_serial_feed_read_raises_oserror_after_device_loss():
    """P4.10: a dead fd must surface as OSError (not silent b""), so the
    reader thread can tell "silence" from "device gone" and reconnect."""
    import os

    master, slave = os.openpty()
    dev = os.ttyname(slave)
    feed = SerialNmeaFeed(dev, baud=9600)
    feed.open()
    os.close(feed._fd)  # simulate the node vanishing under an open handle
    try:
        with pytest.raises(OSError):
            feed.read(timeout=0.1)
    finally:
        feed.close()
        os.close(master)
        os.close(slave)


def test_gps_source_reconnects_after_device_loss(monkeypatch):
    """P4.10 USB hot-replug: unplug → stale status → backoff reopen (the
    first retry may still fail while the device re-enumerates) → fixes and
    the "active" status resume — no daemon restart."""
    import threading

    import atcaption_daemon.gps as gps_mod

    monkeypatch.setattr(gps_mod, "_RECONNECT_BACKOFF_START_SEC", 0.01)
    monkeypatch.setattr(gps_mod, "_RECONNECT_BACKOFF_MAX_SEC", 0.02)

    class FlakyFeed:
        """Open at start; one mid-stream device loss; first reopen fails."""

        def __init__(self):
            self.open_attempts = 0
            self.reads = 0
            self.opened = True  # as after a successful GpsSource.start()

        def open(self):
            self.open_attempts += 1
            if self.open_attempts == 1:
                raise GpsError("device not present yet")  # replug gap
            self.opened = True

        def read(self, timeout: float) -> bytes:
            if not self.opened:
                raise OSError(19, "No such device")
            self.reads += 1
            if self.reads == 1:
                return (gga_line(48.1173, 11.5167) + "\r\n").encode()
            if self.reads == 2:
                raise OSError(19, "No such device")  # unplugged mid-stream
            if self.reads == 3:
                return (gga_line(47.4, 11.2) + "\r\n").encode()  # back
            return b""

        def close(self):
            self.opened = False

    feed = FlakyFeed()
    fixes: list[GpsFix] = []
    statuses: list[str] = []
    gps = GpsSource(device="/dev/flaky", on_fix=fixes.append, on_status=statuses.append)
    gps._serial_feed = feed
    t = threading.Thread(target=gps._run_serial, daemon=True)
    t.start()
    try:
        assert wait_until(lambda: len(fixes) >= 2, timeout=5.0), statuses
    finally:
        gps._stopping.set()
        t.join(timeout=2.0)
    assert feed.open_attempts == 2  # failed retry + successful reopen
    assert "stale" in statuses and "active" in statuses
    assert fixes[1].lat == pytest.approx(47.4, abs=1e-4)


def test_file_feed_replays(tmp_path):
    p = tmp_path / "capture.nmea"
    p.write_text(
        RECORDED_GGA + "\r\n" + RECORDED_RMC + "\r\n" + "$GPGGA,corrupt\r\n" + "\n"
    )
    fixes: list[GpsFix] = []
    src = GpsSource(feed=FileNmeaFeed(p), on_fix=fixes.append)
    assert src.pump() == 4  # every line counted, garbage skipped
    assert len(fixes) == 2  # GGA + RMC both parsed (CRLF stripped)
    assert fixes[0].valid and fixes[1].rmc_ok is True


def test_on_fix_exception_does_not_kill_the_feed():
    def boom(fix):
        raise RuntimeError("sink down")

    src = GpsSource(feed=ListNmeaFeed([gga_line(48.0, 11.0)]), on_fix=boom)
    src.pump()  # must not raise
    assert src.current_fix() is not None


# ---------------------------------------------------------------------------
# churn rule (decided 2026-12-11): rebuild only after radius − 5 nm
# ---------------------------------------------------------------------------


def test_haversine_nm():
    assert haversine_nm(0, 0, 1, 0) == pytest.approx(60.04, abs=0.1)  # 1° lat ≈ 60 nm
    assert haversine_nm(0, 0, 0, 1) == pytest.approx(60.04, abs=0.1)  # equator 1° lon
    # at 48°N a degree of longitude shrinks by cos(48°)
    assert haversine_nm(48, 0, 48, 1) == pytest.approx(60.04 * math.cos(math.radians(48)), abs=0.2)
    assert haversine_nm(48.1, 11.5, 48.1, 11.5) == 0.0
    # symmetric
    assert haversine_nm(48, 11, 40, 3) == pytest.approx(haversine_nm(40, 3, 48, 11))


def test_rebuild_threshold_tracks_radius():
    assert gps_rebuild_threshold_nm(20.0) == 15.0  # clamp floor → 15
    assert gps_rebuild_threshold_nm(50.0) == 45.0  # default radius → 45
    assert gps_rebuild_threshold_nm(100.0) == 95.0  # clamp ceiling → 95
    assert gps_rebuild_threshold_nm(3.0) == 1.0  # degenerate radius → floor (belt-and-braces)


def test_overlay_rebuild_decision_matrix():
    fix = GpsFix(lat=48.0, lon=11.0, quality=1, num_sats=8)
    invalid = GpsFix(lat=48.0, lon=11.0, quality=0, num_sats=0)

    # bootstrap: nothing built yet → the first fix must produce an overlay
    needed, reason = overlay_rebuild_needed(fix=fix, last_build_pos=None, radius_nm=50)
    assert needed and "bootstrap" in reason

    # inaccurate fix → never update (user rule)
    needed, reason = overlay_rebuild_needed(fix=invalid, last_build_pos=(48.0, 11.0), radius_nm=50)
    assert not needed and "accurate" in reason

    # inside the threshold → hold (the 1 Hz firehose must not churn)
    needed, reason = overlay_rebuild_needed(fix=fix, last_build_pos=(48.0, 11.0), radius_nm=50)
    assert not needed and "threshold" in reason
    one_nm = (48.0 + 1.0 / 60.0, 11.0)  # 1 arcmin ≈ 1 nm
    needed, _ = overlay_rebuild_needed(fix=GpsFix(lat=one_nm[0], lon=one_nm[1], quality=1, num_sats=8),
                                       last_build_pos=(48.0, 11.0), radius_nm=50)
    assert not needed

    # past the threshold (45 nm at radius 50) → rebuild
    far = (48.0 + 46.0 / 60.0, 11.0)  # 46 nm north
    needed, reason = overlay_rebuild_needed(fix=GpsFix(lat=far[0], lon=far[1], quality=1, num_sats=8),
                                            last_build_pos=(48.0, 11.0), radius_nm=50)
    assert needed and "46" in reason

    # exactly at the threshold → rebuild (>= semantics)
    edge = (48.0 + 45.0 / 60.0, 11.0)
    needed, _ = overlay_rebuild_needed(fix=GpsFix(lat=edge[0], lon=edge[1], quality=1, num_sats=8),
                                       last_build_pos=(48.0, 11.0), radius_nm=50)
    assert needed

    # smaller radius → smaller threshold → same move rebuilds more easily
    needed_small, _ = overlay_rebuild_needed(fix=GpsFix(lat=far[0], lon=far[1], quality=1, num_sats=8),
                                             last_build_pos=(48.0, 11.0), radius_nm=20)
    assert needed_small


def test_verify_checksum_requires_two_hex_chars():
    assert verify_checksum("GPGGA,123", "47") is False
    assert verify_checksum("GPGGA,1", "4") is False
    assert verify_checksum("GPGGA,1", "00EXTRA") is False
    assert haversine_nm(0.0, 0.0, 0.0, 180.0) == pytest.approx(math.pi * 3440.065, rel=1e-6)


def test_serial_stale_callback_fires_once_per_silence_episode(tmp_path):
    class SilentFeed:
        def open(self):
            pass

        def read(self, timeout: float) -> bytes:
            time.sleep(0.02)
            return b""

        def close(self):
            pass

    import time

    statuses: list[str] = []
    gps = GpsSource(device="/dev/null", stale_sec=0.05, on_status=statuses.append)
    gps._serial_feed = SilentFeed()
    import threading

    t = threading.Thread(target=gps._run_serial, daemon=True)
    t.start()
    assert wait_until(lambda: statuses.count("stale") == 1, timeout=2.0)
    time.sleep(0.12)
    gps._stopping.set()
    t.join(timeout=2.0)
    assert statuses.count("stale") == 1
