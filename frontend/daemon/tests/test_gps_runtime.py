"""P1.13 wiring tests — GPS fixes driving the hotword overlay inside the
real DaemonRuntime, with the churn rule decided 2026-12-11:

* a valid fix bootstraps the overlay (nothing built yet);
* fixes **within** ``radius − 5 nm`` of the last build NEVER rebuild it
  (the 1 Hz firehose must not churn the hotword stack);
* an inaccurate/invalid fix never updates anything (overlay holds);
* ``set_location`` is a manual override (latest-wins) until a fix moves past
  the threshold, which lets GPS reclaim;
* radius/callsign changes rebuild at the *effective* location (GPS when a
  fix drives, not silently back to manual);
* ``location_source`` in state reflects the active source;
* Q3: no GPS configured → byte-identical behavior; broken GPS → warn
  diagnostic, daemon lives.

Fixes are injected through the simulated feed (ListNmeaFeed + pump) — the
runtime's real ``_on_gps_fix`` callback logic runs, synchronously, at the
exact moments the test chooses.
"""

from __future__ import annotations

import json
import time
from pathlib import Path

from atcaption_daemon.gps import GpsSource, ListNmeaFeed
from atcaption_daemon.ipc.contract import (
    Diagnostics,
    SetHotwordRadius,
    SetLocation,
    TranscriptFinal,
)
from test_gps import gga_line, rmc_line
from test_ipc_server import wait_until
from test_runtime import ONE_UTTERANCE, FakeTranscriber, ScriptedSource, make_runtime, of_type

from atcaption_daemon.hotwords.stack import HotwordStackManager

# A fixed reference position (Bavaria — far from any US index entry, so
# overlay contents differ measurably from the KPHF-area manual location).
LAT0, LON0 = 48.0, 11.0
NM_PER_DEG_LAT = 60.0


def fix_at(nm_north: float, east_nm: float = 0.0) -> str:
    """GGA line ``nm_north`` nautical miles north (and optionally east) of LAT0/LON0."""
    return gga_line(LAT0 + nm_north / NM_PER_DEG_LAT, LON0 + east_nm / 60.0)


class GpsRig:
    """Runtime + injected simulated GPS + event capture, started or not.

    ``inject_gps=False`` leaves the runtime to build its own source from
    ``settings.gps_device`` / the ``gps_device`` override (hardware-failure
    tests); the injected source gets the runtime's real fix callbacks wired
    in ``_start_gps``, so ``pump()`` drives production logic synchronously.
    """

    def __init__(self, tmp_path, *, settings_doc=None, inject_gps=True, **rt_kwargs):
        tmp_path = Path(tmp_path)
        tmp_path.mkdir(parents=True, exist_ok=True)
        if settings_doc is not None:
            (tmp_path / "settings.json").write_text(json.dumps(settings_doc))
        self.stacks = HotwordStackManager()
        self.feed = ListNmeaFeed()
        self.gps = GpsSource(feed=self.feed) if inject_gps else None
        self.source = ScriptedSource(ONE_UTTERANCE)
        self.tr = FakeTranscriber()
        kwargs = dict(rt_kwargs)
        if inject_gps:
            kwargs["gps"] = self.gps
        self.rt, self.store, self.events = make_runtime(
            tmp_path, self.source, self.tr, self.stacks, **kwargs
        )

    def start(self) -> None:
        self.rt.start()

    def pump_fix(self, line: str) -> None:
        self.feed.extend([line])
        self.gps.pump()

    def rebuild_msgs(self) -> list[str]:
        return [e.msg for e in of_type(self.events, Diagnostics) if "overlay rebuilt from GPS" in e.msg]

    def state(self):
        return self.rt.build_state()


# ---------------------------------------------------------------------------
# Q3: the no-GPS path is unchanged
# ---------------------------------------------------------------------------


def test_no_gps_configured_runs_unchanged(tmp_path):
    stacks = HotwordStackManager()
    rt, store, events = make_runtime(
        tmp_path, ScriptedSource(ONE_UTTERANCE), FakeTranscriber(), stacks
    )
    rt.start()
    assert rt._gps is None  # no GPS code runs at all
    assert wait_until(lambda: of_type(events, TranscriptFinal))
    state = rt.build_state()
    assert state.settings["location_source"] is None  # nothing configured
    assert state.settings["gps_available"] is False
    assert state.settings["gps_lat"] is None and state.settings["gps_lon"] is None
    rt.stop()


# ---------------------------------------------------------------------------
# bootstrap + churn rule (the decision)
# ---------------------------------------------------------------------------


def test_first_valid_fix_bootstraps_the_overlay(tmp_path):
    rig = GpsRig(tmp_path)
    rig.start()
    assert rig.stacks.current().location is None  # nothing built yet
    v1 = rig.stacks.version

    rig.pump_fix(fix_at(0))  # one fix, ~at the reference point
    assert rig.stacks.version == v1 + 1
    loc = rig.stacks.current().location
    assert loc is not None and loc.source == "gps"
    assert loc.lat == round(LAT0, 4) and loc.lon == round(LON0, 4)

    assert rig.state().settings["location_source"] == "gps"
    assert rig.state().settings["gps_available"] is True
    assert rig.state().settings["gps_lat"] == round(LAT0, 4)
    assert rig.state().settings["gps_lon"] == round(LON0, 4)
    assert any("GPS fix acquired" in e.msg for e in of_type(rig.events, Diagnostics))
    assert len(rig.rebuild_msgs()) == 1 and "bootstrap" in rig.rebuild_msgs()[0]
    rig.rt.stop()


def test_nearby_fixes_never_rebuild_churn(tmp_path):
    """The user rule: within radius − 5 nm of the last build → no update."""
    rig = GpsRig(tmp_path)  # radius defaults to 50 → threshold 45 nm
    rig.start()
    rig.pump_fix(fix_at(0))
    v = rig.stacks.version

    # 1 nm, 10 nm, 44.9 nm — all inside the threshold: the stack must not move
    for nm in (1.0, 10.0, 44.9):
        rig.pump_fix(fix_at(nm))
        assert rig.stacks.version == v, f"a {nm} nm move must not rebuild"
    assert len(rig.rebuild_msgs()) == 1  # still just the bootstrap

    # 46 nm — past the threshold: rebuild, anchored at the new position
    rig.pump_fix(fix_at(46))
    assert rig.stacks.version == v + 1
    loc = rig.stacks.current().location
    assert loc.source == "gps"
    assert abs(loc.lat - (LAT0 + 46 / NM_PER_DEG_LAT)) < 1e-3
    msgs = rig.rebuild_msgs()
    assert len(msgs) == 2 and "46" in msgs[1]

    # …and the new anchor holds: 5 nm from the NEW position is still no-op
    v2 = rig.stacks.version
    rig.pump_fix(fix_at(51))  # 5 nm past the rebuild point
    assert rig.stacks.version == v2
    rig.rt.stop()


def test_threshold_tracks_the_radius_setting(tmp_path):
    rig = GpsRig(tmp_path)
    rig.start()
    rig.rt.handle_command(None, SetHotwordRadius(nm=20))  # threshold 15 nm
    rig.pump_fix(fix_at(0))
    v = rig.stacks.version
    rig.pump_fix(fix_at(14))  # inside 15 → hold
    assert rig.stacks.version == v
    rig.pump_fix(fix_at(16))  # past 15 → rebuild
    assert rig.stacks.version == v + 1
    rig.rt.stop()


# ---------------------------------------------------------------------------
# inaccurate fixes never update (§8 "accurate location")
# ---------------------------------------------------------------------------


def test_invalid_fixes_hold_the_overlay(tmp_path):
    rig = GpsRig(tmp_path)
    rig.start()
    rig.pump_fix(fix_at(0))  # bootstrap with a valid fix
    v = rig.stacks.version

    # quality 0 (no fix) → ignored, overlay holds, one "holding" diagnostic
    rig.pump_fix(gga_line(LAT0 + 1.0, LON0, quality=0, sats=0))
    assert rig.stacks.version == v
    assert any("holding last overlay" in e.msg for e in of_type(rig.events, Diagnostics))
    assert rig.state().settings["location_source"] != "gps"

    # RMC veto: a fresh runtime whose GGA is contradicted by RMC status V
    rig2 = GpsRig(tmp_path / "rig2")
    rig2.start()
    rig2.feed.extend([gga_line(LAT0, LON0), rmc_line(LAT0, LON0, status="V")])
    rig2.gps.pump()
    # GGA alone bootstrapped; the RMC V veto invalidates the merged fix
    assert rig2.stacks.current().location is not None
    assert rig2.state().settings["location_source"] != "gps"
    rig.rt.stop()
    rig2.rt.stop()


def test_stale_feed_holds_and_reports(tmp_path):
    rig = GpsRig(tmp_path)
    rig.start()
    rig.pump_fix(fix_at(0))
    assert rig.state().settings["location_source"] == "gps"

    rig.rt._on_gps_status("stale")
    assert any("feed silent" in e.msg for e in of_type(rig.events, Diagnostics))
    assert rig.state().settings["location_source"] != "gps"
    assert rig.state().settings["gps_available"] is False

    rig.rt._on_gps_status("active")
    assert rig.state().settings["location_source"] == "gps"
    assert rig.state().settings["gps_available"] is True

    # aged-out fix (belt-and-braces freshness, independent of the feed watchdog)
    with rig.rt._gps_lock:
        rig.rt._gps_fix_at = time.monotonic() - 999
    assert rig.state().settings["location_source"] != "gps"
    assert rig.state().settings["gps_available"] is False
    rig.rt.stop()


# ---------------------------------------------------------------------------
# manual override: latest-wins, GPS reclaims past the threshold
# ---------------------------------------------------------------------------


def test_manual_location_overrides_until_gps_moves_past_threshold(tmp_path):
    rig = GpsRig(tmp_path)
    rig.start()
    rig.pump_fix(fix_at(0))  # GPS bootstrap at (48.0, 11.0)
    kphf = rig.stacks.find_airport("KPHF")
    assert kphf is not None

    ack = rig.rt.handle_command(None, SetLocation(ident="KPHF"))
    assert ack.ok
    loc = rig.stacks.current().location
    assert loc.source == "manual" and loc.ident == "KPHF"
    assert rig.state().settings["location_source"] == "manual"
    v = rig.stacks.version

    # a fix 1 nm from KPHF → inside the threshold → manual holds
    rig.pump_fix(gga_line(kphf.lat + 1.0 / 60.0, kphf.lon))
    assert rig.stacks.version == v
    assert rig.state().settings["location_source"] == "manual"

    # a fix 46 nm from KPHF → past the threshold → GPS reclaims
    rig.pump_fix(gga_line(kphf.lat + 46.0 / 60.0, kphf.lon))
    assert rig.stacks.version == v + 1
    assert rig.stacks.current().location.source == "gps"
    assert rig.state().settings["location_source"] == "gps"
    rig.rt.stop()


def test_radius_change_rebuilds_at_the_gps_position(tmp_path):
    """Regression guard: an explicit settings change must not silently drop
    back to the (absent) manual location while a fix drives the overlay."""
    rig = GpsRig(tmp_path)
    rig.start()
    rig.pump_fix(fix_at(0))
    assert rig.stacks.current().location.source == "gps"

    rig.rt.handle_command(None, SetHotwordRadius(nm=30))
    loc = rig.stacks.current().location
    assert loc is not None and loc.source == "gps", "radius change lost the GPS position"
    assert rig.stacks.current().radius_nm == 30
    assert rig.state().settings["location_source"] == "gps"
    rig.rt.stop()


# ---------------------------------------------------------------------------
# hardware failure degrades, never dies (Q3)
# ---------------------------------------------------------------------------


def test_missing_gps_device_degrades_to_warn(tmp_path):
    rig = GpsRig(
        tmp_path / "rig",
        settings_doc={"v": 1, "gps_device": "/nonexistent/ttyGPS"},
        inject_gps=False,
    )
    rig.start()
    assert rig.rt._gps is None  # construction failed → degraded
    warns = [e.msg for e in of_type(rig.events, Diagnostics) if "GPS unavailable" in e.msg]
    assert warns, rig.events
    assert wait_until(lambda: of_type(rig.events, TranscriptFinal))  # daemon lives on
    rig.rt.stop()


def test_gps_device_cli_override(tmp_path):
    rig = GpsRig(tmp_path, inject_gps=False, gps_device="/nonexistent/ttyCLI")
    rig.start()
    assert rig.rt._gps is None
    assert any("GPS unavailable" in e.msg for e in of_type(rig.events, Diagnostics))
    rig.rt.stop()


def test_manual_set_location_wins_race_against_inflight_gps_rebuild(tmp_path):
    import threading

    rig = GpsRig(tmp_path)
    rig.start()

    entered = threading.Event()
    release = threading.Event()
    orig_update = rig.stacks.update

    def slow_gps_update(*args, **kwargs):
        loc = kwargs.get("location")
        if loc is not None and loc.source == "gps" and not entered.is_set():
            entered.set()
            release.wait(timeout=5.0)
        return orig_update(*args, **kwargs)

    rig.stacks.update = slow_gps_update
    t = threading.Thread(target=lambda: rig.pump_fix(fix_at(0)), daemon=True)
    t.start()
    assert entered.wait(timeout=2.0)

    # While GPS rebuild is in-flight, user manually sets KPAO.
    ack = rig.rt.handle_command(None, SetLocation(ident="KPAO"))
    assert ack.ok
    release.set()
    t.join(timeout=5.0)

    assert rig.state().settings["location_source"] == "manual"
    assert rig.stacks.current().location.source == "manual"
    assert rig.stacks.current().location.ident == "KPAO"
    rig.rt.stop()
