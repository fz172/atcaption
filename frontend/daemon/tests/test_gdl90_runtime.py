"""P4.5 + P4.6 runtime integration tests: GDL 90 ownship/traffic wiring,
live sensor-edge UI State broadcasts, failure resilience, and manual fallback.
"""

from __future__ import annotations

import threading

from atcaption_daemon.audio.base import FRAME_BYTES, AudioSource
from atcaption_daemon.gdl90 import (
    MSG_FISB_UPLINK,
    MSG_OWNSHIP,
    MSG_TRAFFIC,
    Gdl90Source,
    encode_frame,
    encode_heartbeat,
    encode_report,
)
from atcaption_daemon.gps import GpsSource, ListNmeaFeed
from atcaption_daemon.hotwords.stack import HotwordStackManager
from atcaption_daemon.ipc.contract import (
    Diagnostics,
    SetLocation,
    State,
    TranscriptFinal,
)
from test_gps import gga_line
from test_ipc_server import wait_until
from test_runtime import FakeTranscriber, ScriptedSource, make_runtime, of_type, silence_frames, tone_frames

# E16 (San Martin) coordinates
E16_LAT, E16_LON = 37.0817, -121.5969


class ControlledSpeechSource(AudioSource):
    """Emits queued speech bursts on demand while keeping the daemon alive."""

    def __init__(self) -> None:
        self._batches: list[list[bytes]] = []
        self._cond = threading.Condition()
        self._closed = False

    def open(self) -> None:
        pass

    def close(self) -> None:
        with self._cond:
            self._closed = True
            self._cond.notify_all()

    def push_utterance(self) -> None:
        frames = silence_frames(10) + tone_frames(20) + silence_frames(20)
        with self._cond:
            self._batches.extend([[f] for f in frames])
            self._cond.notify_all()

    def frames(self):
        idle = b"\x00" * FRAME_BYTES
        while True:
            with self._cond:
                if self._closed:
                    return
                if self._batches:
                    chunk = self._batches.pop(0)[0]
                else:
                    chunk = idle
            yield chunk
            with self._cond:
                if not self._batches and not self._closed:
                    self._cond.wait(timeout=0.02)


def _packet_e16(*, gps_valid: bool = True, include_ownship: bool = True, traffic: tuple[str, ...] = ()) -> bytes:
    frames = [encode_frame(encode_heartbeat(gps_valid=gps_valid, utc_ok=True, timestamp_sec=100))]
    if include_ownship:
        frames.append(
            encode_frame(
                encode_report(
                    MSG_OWNSHIP,
                    icao="F00001",
                    lat=E16_LAT,
                    lon=E16_LON,
                    nic=8 if gps_valid else 0,
                    nacp=9 if gps_valid else 0,
                )
            )
        )
    for idx, cs in enumerate(traffic):
        frames.append(
            encode_frame(
                encode_report(
                    MSG_TRAFFIC,
                    icao=f"A800{idx:02X}",
                    lat=E16_LAT + 0.01 * (idx + 1),
                    lon=E16_LON,
                    callsign=cs,
                )
            )
        )
    return b"".join(frames)


# ---------------------------------------------------------------------------
# P4.5: GDL 90 drives ownship GPS overlay + nearby_callsigns cleanup
# ---------------------------------------------------------------------------


def test_gdl90_ownship_and_traffic_wire_into_overlay_and_postprocess(tmp_path):
    clock = [100.0]
    gdl = Gdl90Source(passive=True, stale_sec=10.0, clock=lambda: clock[0])
    src = ControlledSpeechSource()
    tr = FakeTranscriber(text="November 5761696, San Martin traffic.")
    stacks = HotwordStackManager()
    rt, _, events = make_runtime(tmp_path, src, tr, stacks, gdl90=gdl, gdl90_addr="off")
    rt.start()
    try:
        # Initially offline
        s0 = rt.build_state()
        assert s0.gdl90_available is False
        assert s0.gdl90_traffic_count == 0
        assert s0.settings["gps_available"] is False

        # Feed live GDL 90 heartbeat + ownship near E16 + nearby traffic N61696
        gdl.feed_datagram(_packet_e16(traffic=("N61696", "N25AC")))

        assert stacks.current().location is not None
        assert stacks.current().location.source == "gps"
        assert "San Martin" in stacks.current().overlay_airports
        assert stacks.current().active_runways == ("14", "32")

        s1 = rt.build_state()
        assert s1.gdl90_available is True
        assert s1.gdl90_traffic_count == 2
        assert s1.settings["gps_available"] is True
        assert s1.settings["location_source"] == "gps"

        # Now trigger one spoken utterance; adsb_callsign_cleanup should use live N61696!
        src.push_utterance()
        assert wait_until(lambda: len(of_type(events, TranscriptFinal)) >= 1, timeout=5.0)
        final = of_type(events, TranscriptFinal)[0]
        assert "N61696" in final.text, final.text
        assert "5761696" not in final.text
    finally:
        rt.stop()


# ---------------------------------------------------------------------------
# P4.6: live proactive State broadcasts + failure/recovery + manual fallback
# ---------------------------------------------------------------------------


def test_gdl90_sensor_edges_broadcast_live_state_and_preserve_manual_fallback(tmp_path):
    clock = [10.0]
    gdl = Gdl90Source(passive=True, stale_sec=5.0, clock=lambda: clock[0])
    src = ControlledSpeechSource()
    tr = FakeTranscriber(text="San Martin traffic, Cessna 25AC downwind.")
    stacks = HotwordStackManager()
    rt, _, events = make_runtime(tmp_path, src, tr, stacks, gdl90=gdl, gdl90_addr="off")
    rt.start()
    try:
        # 1. Corrupt bytes & FIS-B uplink never crash or emit bogus State
        assert gdl.feed_datagram(b"\x7e\xde\xad\xbe\xef\x7e") == 0
        assert rt.build_state().gdl90_available is False

        # FIS-B 0x07 alone still marks link active and broadcasts a State snapshot
        clock[0] = 11.0
        gdl.feed_datagram(encode_frame(bytes([MSG_FISB_UPLINK, 0x01, 0x02, 0x03])))
        states = of_type(events, State)
        assert len(states) >= 1
        assert states[-1].gdl90_available is True
        assert states[-1].gdl90_traffic_count == 0
        assert states[-1].settings["gps_available"] is False

        # 2. Valid ownship + 3 nearby traffic → proactive State broadcast with GPS AVAILABLE + 3 nearby
        clock[0] = 12.0
        gdl.feed_datagram(_packet_e16(traffic=("N61696", "N25AC", "N4HP")))
        states = of_type(events, State)
        assert states[-1].gdl90_available is True
        assert states[-1].gdl90_traffic_count == 3
        assert states[-1].settings["gps_available"] is True
        assert states[-1].settings["location_source"] == "gps"

        # 3. Heartbeat clears gps_valid=False → proactive State flips gps_available False
        clock[0] = 13.0
        gdl.feed_datagram(_packet_e16(gps_valid=False, include_ownship=False))
        states = of_type(events, State)
        assert states[-1].settings["gps_available"] is False

        # User sets manual airport code KPHF while GPS is invalid
        ack = rt.handle_command(None, SetLocation(ident="KPHF"))
        assert ack.ok
        assert stacks.current().location.ident == "KPHF"

        # 4. UDP silence > stale_sec → GDL 90 offline, traffic=0, manual overlay preserved
        clock[0] = 25.0
        gdl.check_stale()
        states = of_type(events, State)
        assert states[-1].gdl90_available is False
        assert states[-1].gdl90_traffic_count == 0
        assert states[-1].settings["gps_available"] is False
        assert stacks.current().location.ident == "KPHF"
        assert any("GDL 90 feed silent" in d.msg for d in of_type(events, Diagnostics))

        # Transcription still works seamlessly while GDL 90 is offline
        src.push_utterance()
        assert wait_until(lambda: len(of_type(events, TranscriptFinal)) >= 1, timeout=5.0)

        # 5. Valid GDL 90 resumes (E16 is >45 nm threshold from KPHF) → automatic recovery!
        clock[0] = 30.0
        gdl.feed_datagram(_packet_e16(traffic=("N61696", "N25AC")))
        states = of_type(events, State)
        assert states[-1].gdl90_available is True
        assert states[-1].gdl90_traffic_count == 2
        assert states[-1].settings["gps_available"] is True
        assert states[-1].settings["location_source"] == "gps"
    finally:
        rt.stop()


def test_nmea_gps_edges_broadcast_live_state(tmp_path):
    feed = ListNmeaFeed()
    gps = GpsSource(feed=feed)
    src = ScriptedSource(silence_frames(5))
    tr = FakeTranscriber()
    stacks = HotwordStackManager()
    rt, _, events = make_runtime(tmp_path, src, tr, stacks, gps=gps, gdl90_addr="off")
    rt.start()
    try:
        feed.extend([gga_line(E16_LAT, E16_LON, quality=1, sats=8)])
        gps.pump()
        states = of_type(events, State)
        assert len(states) == 1
        assert states[-1].settings["gps_available"] is True

        # Steady 1 Hz move (< threshold) must NOT spam extra State broadcasts.
        feed.extend([gga_line(E16_LAT + 0.01, E16_LON, quality=1, sats=8)])
        gps.pump()
        assert len(of_type(events, State)) == 1

        # Fix lost → pushes State with gps_available=False.
        feed.extend([gga_line(E16_LAT, E16_LON, quality=0, sats=0)])
        gps.pump()
        states = of_type(events, State)
        assert len(states) == 2
        assert states[-1].settings["gps_available"] is False
    finally:
        rt.stop()


def test_gdl90_bind_failure_degrades_cleanly_to_warn(tmp_path):
    import socket

    busy = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    # Bind without SO_REUSEPORT on an ephemeral port to inspect error resilience cleanly
    busy.bind(("127.0.0.1", 0))
    port = busy.getsockname()[1]
    try:
        src = ScriptedSource(silence_frames(2) + tone_frames(15) + silence_frames(15))
        tr = FakeTranscriber(text="42, climb and maintain 15,000.")
        stacks = HotwordStackManager()
        # Even if port cannot be bound cleanly or source raises on start, daemon lives.
        bad_gdl = Gdl90Source(host="255.255.255.254", port=port)
        rt, _, events = make_runtime(tmp_path, src, tr, stacks, gdl90=bad_gdl, gdl90_addr="off")
        rt.start()
        try:
            assert wait_until(lambda: len(of_type(events, TranscriptFinal)) >= 1, timeout=5.0)
            assert rt.build_state().gdl90_available is False
            assert any("GDL 90 failed to start" in d.msg for d in of_type(events, Diagnostics))
        finally:
            rt.stop()
    finally:
        busy.close()
