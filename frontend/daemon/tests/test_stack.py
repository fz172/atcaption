"""P1.5 tests: hotword stack manager (REQUIREMENTS §8).

Uses a small synthetic airport index (exact control over expectations) plus
temp hotword files, so layering/order/dedup/rebuild semantics are tested
without touching the real 25 k-row CSV.
"""

from __future__ import annotations

import threading

import pytest

from atcaption_daemon.hotwords.overlay import find_airports_module
from atcaption_daemon.hotwords.stack import (
    HotwordStackManager,
    Location,
    _parse_hotword_file,
    _sanitize_callsign,
)

# Mini index: 3 real-ish airports + 1 heliport (must be filtered by default).
INDEX_CSV = """ident,name,spoken_name,type,municipality,lat,lon
KAAA,Test Alpha Airport,Test Alpha,large_airport,Testville,37.000,-122.000
KBBB,Test Beta Municipal Airport,test beta,medium_airport,Betatown,37.100,-121.900
KCCC,Test Gamma Field,,small_airport,Gammatown,37.200,-121.800
KHHH,Some Hospital Heliport,Some Hospital,heliport,Testville,37.001,-122.001
"""


@pytest.fixture
def env(tmp_path):
    index = tmp_path / "airport_coords.csv"
    index.write_text(INDEX_CSV)
    atc = tmp_path / "atc_hotwords.txt"
    atc.write_text(
        "# comment line\n"
        "\n"
        "roger\n"
        "wilco^3.0\n"          # boost suffix passes through (runtime endpoint bonus)
        "maintain two seven zero\n"
    )
    airlines = tmp_path / "airlines.txt"
    airlines.write_text("Cessna 172\nBoeing 737\n")
    mod = find_airports_module()

    def make(**kw):
        kw.setdefault("atc_file", atc)
        kw.setdefault("airlines_file", airlines)
        kw.setdefault("index_file", index)
        kw.setdefault("airports_mod", mod)
        return HotwordStackManager(**kw)

    return make, mod


# ---------------------------------------------------------------------------
# static file parsing
# ---------------------------------------------------------------------------


def test_parse_strips_comments_and_blanks_keeps_boost_suffixes(tmp_path):
    # Per-phrase ^N suffixes ride through to the server payload (runtime
    # endpoint bonus) — only comments/blanks are stripped. Amended 2026-12-17.
    f = tmp_path / "hw.txt"
    f.write_text("# c\n\nroger\nwilco^3.0\n  spaced  \nphrase^2\n")
    assert _parse_hotword_file(f) == ["roger", "wilco^3.0", "spaced", "phrase^2"]


def test_parse_missing_file_is_empty(tmp_path):
    assert _parse_hotword_file(tmp_path / "nope.txt") == []


def test_callsign_sanitization():
    assert _sanitize_callsign(" n717dc ") == "N717DC"
    assert _sanitize_callsign("Speedbird 123") == "SPEEDBIRD 123"
    assert _sanitize_callsign("") is None
    assert _sanitize_callsign(None) is None
    assert _sanitize_callsign("bad*chars!") is None  # symbols rejected
    assert _sanitize_callsign("A" * 17) is None  # over-long → rejected, not truncated
    assert _sanitize_callsign("A" * 16) is not None  # exactly at the cap → ok


# ---------------------------------------------------------------------------
# layering (§8 order) + dedup
# ---------------------------------------------------------------------------


def test_layer_order_and_content(env):
    make, _ = env
    mgr = make()
    s = mgr.current()
    # Layers 1+2 loaded at construction; no location yet → no overlay.
    assert s.hotwords[:4] == ("roger", "wilco^3.0", "maintain two seven zero", "Cessna 172")
    assert s.overlay_id is None
    assert s.layer_counts == {"atc": 3, "airlines": 2, "total": 5}
    assert s.version == 1


def test_overlay_layer_inserted_before_callsign(env):
    make, _ = env
    mgr = make()
    loc = Location(lat=37.0, lon=-122.0, ident="KAAA")
    s = mgr.update(location=loc, radius_nm=30, callsign="n717dc")
    # overlay phrases sit between the airlines layer and the callsign.
    overlay_start = s.layer_counts["atc"] + s.layer_counts["airlines"]
    overlay = s.hotwords[overlay_start:-1]
    assert s.hotwords[-1] == "N717DC"
    assert s.callsign == "N717DC"
    assert "Test Alpha" in overlay
    assert s.overlay_id is not None and len(s.overlay_id) == 12
    assert s.layer_counts["overlay"] == len(overlay)
    assert s.location is loc or s.location == loc


def test_heliport_excluded_from_overlay(env):
    make, _ = env
    mgr = make()
    s = mgr.update(location=Location(lat=37.0, lon=-122.0), radius_nm=30)
    assert "Some Hospital" not in s.hotwords


def test_spoken_name_derived_and_title_cased(env):
    """KCCC has no spoken_name → derived from name; KBBB lower-case → Title-Cased."""
    make, _ = env
    mgr = make()
    s = mgr.update(location=Location(lat=37.15, lon=-121.85), radius_nm=30)
    assert "Test Beta" in s.hotwords  # 'test beta' → Title Case
    # 'Test Gamma Field' keeps its trailing "Field" (derive_spoken_name only
    # strips airport-type suffixes, not bare "Field") — Title-Cased as stored.
    assert "Test Gamma Field" in s.hotwords


def test_dedup_exact_and_preserves_distinct_casing(env, tmp_path):
    _, mod = env
    atc = tmp_path / "atc_case.txt"
    atc.write_text("roger\nROGER\ndew point\nDew point\n")
    airlines = tmp_path / "airlines_case.txt"
    airlines.write_text("Cessna 172\n")
    index = tmp_path / "airport_coords.csv"
    mgr = HotwordStackManager(
        atc_file=atc,
        airlines_file=airlines,
        index_file=index,
        airports_mod=mod,
    )
    s = mgr.update(location=Location(lat=37.0, lon=-122.0), radius_nm=30, callsign="ROGER")
    # Exact match "ROGER" from callsign deduplicates against layer-1 "ROGER";
    # distinct casing variants ("roger" vs "ROGER", "dew point" vs "Dew point") stay.
    assert s.hotwords.count("ROGER") == 1
    assert s.hotwords.count("roger") == 1
    assert "dew point" in s.hotwords and "Dew point" in s.hotwords
    assert s.layer_counts["callsign"] == 1


# ---------------------------------------------------------------------------
# rebuild semantics (P1.5 done-when)
# ---------------------------------------------------------------------------


def test_update_idempotent_and_version_bumps(env):
    make, _ = env
    mgr = make()
    loc = Location(lat=37.0, lon=-122.0, ident="KAAA")
    s1 = mgr.update(location=loc, radius_nm=50, callsign="N1")
    v1 = s1.version
    s2 = mgr.update(location=loc, radius_nm=50, callsign="N1")  # identical
    assert s2 is s1 and s2.version == v1
    s3 = mgr.update(location=loc, radius_nm=75, callsign="N1")  # radius change
    assert s3.version == v1 + 1
    assert s3.overlay_id != s1.overlay_id
    s4 = mgr.update(location=None, radius_nm=75, callsign="N1")  # location cleared
    assert s4.version == v1 + 2
    assert s4.overlay_id is None


def test_location_validation(env):
    make, _ = env
    mgr = make()
    with pytest.raises(ValueError):
        Location(lat=999, lon=0)
    with pytest.raises(ValueError):
        Location(lat=0, lon=999)
    with pytest.raises(ValueError):
        Location(lat=0, lon=0, source="cell")


def test_concurrent_update_and_current_stay_consistent(env):
    """Readers always see a complete stack; versions never skip backwards."""
    make, _ = env
    mgr = make()
    errors: list[BaseException] = []
    seen_versions: list[int] = []

    def writer():
        try:
            for i in range(40):
                mgr.update(
                    location=Location(lat=37.0 + i * 0.01, lon=-122.0),
                    radius_nm=30 + (i % 5),
                    callsign=f"N{i}",
                )
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    def reader():
        try:
            for _ in range(200):
                s = mgr.current()
                assert s.version >= 1
                # invariant: no exact duplicates in any snapshot
                assert len(s.hotwords) == len(set(s.hotwords))
                seen_versions.append(s.version)
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=writer) for _ in range(2)]
    threads += [threading.Thread(target=reader) for _ in range(3)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10)
        assert not t.is_alive()
    assert errors == []
    assert seen_versions  # readers ran


def test_missing_index_raises_helpful_error(tmp_path):
    with pytest.raises(FileNotFoundError, match="build_airport_index"):
        HotwordStackManager(index_file=tmp_path / "nope.csv")


def test_stack_carries_active_airport_and_runways_context(tmp_path):
    index = tmp_path / "airport_coords.csv"
    index.write_text(INDEX_CSV)
    runways = tmp_path / "airport_runways.csv"
    runways.write_text("ident,runways\nKAAA,14|32\n")
    atc = tmp_path / "atc.txt"
    atc.write_text("roger\n")
    airlines = tmp_path / "airlines.txt"
    airlines.write_text("Cessna 172\n")

    mgr = HotwordStackManager(
        atc_file=atc,
        airlines_file=airlines,
        index_file=index,
        runways_file=runways,
        frequencies_file=tmp_path / "missing_frequencies.csv",
    )
    s = mgr.update(location=Location(lat=37.0, lon=-122.0, ident="KAAA"), radius_nm=30)
    assert s.active_airport == "Test Alpha"
    assert "Test Alpha" in s.overlay_airports
    assert s.active_runways == ("14", "32")
    assert s.active_frequencies == ()


def test_stack_carries_active_frequencies_context(tmp_path):
    index = tmp_path / "airport_coords.csv"
    index.write_text(INDEX_CSV)
    freqs = tmp_path / "airport_frequencies.csv"
    freqs.write_text("ident,frequencies\nKAAA,118.6|125.0\n")
    atc = tmp_path / "atc.txt"
    atc.write_text("roger\n")
    airlines = tmp_path / "airlines.txt"
    airlines.write_text("Cessna 172\n")

    mgr = HotwordStackManager(
        atc_file=atc,
        airlines_file=airlines,
        index_file=index,
        runways_file=tmp_path / "missing_runways.csv",
        frequencies_file=freqs,
    )
    s = mgr.update(location=Location(lat=37.0, lon=-122.0, ident="KAAA"), radius_nm=30)
    assert s.active_frequencies == ("118.6", "125.0")
    assert s.active_runways == ()


def test_stack_loads_from_explicit_config_dir_outside_repo(tmp_path, monkeypatch):
    from pathlib import Path

    cfg = tmp_path / "custom_config"
    cfg.mkdir()
    (cfg / "atc_hotwords.txt").write_text("roger wilco\n")
    (cfg / "aircraft_airlines_hotwords.txt").write_text("Cessna 182\n")
    (cfg / "airport_coords.csv").write_text(INDEX_CSV)
    (cfg / "airport_runways.csv").write_text("ident,runways\nKAAA,07|25\n")
    (cfg / "airport_frequencies.csv").write_text("ident,frequencies\nKAAA,119.5\n")
    (cfg / "airport_taxiways.csv").write_text("ident,taxiways\nKAAA,A|B|Y1|Y2|Z\n")

    repo_src = str(Path(__file__).resolve().parents[3] / "src")
    monkeypatch.chdir(tmp_path)  # outside repo root

    mgr = HotwordStackManager(config_dir=cfg, src_dir=repo_src)
    s = mgr.update(location=Location(lat=37.0, lon=-122.0, ident="KAAA"), radius_nm=30)
    assert s.active_airport == "Test Alpha"
    assert s.active_runways == ("07", "25")
    assert s.active_frequencies == ("119.5",)
    assert s.active_taxiways == ("A", "B", "Y1", "Y2", "Z")
    assert "roger wilco" in s.hotwords
    assert "Cessna 182" in s.hotwords


def test_stack_carries_static_layers_for_diagnostics(env):
    """The snapshot exposes the two static file layers so the Diagnostics tab
    can show what is loaded (static) vs. what location/callsign drive
    (dynamic: overlay_airports + callsign)."""
    make, _ = env
    mgr = make()
    stack = mgr.current()
    assert stack.static_atc == ("roger", "wilco^3.0", "maintain two seven zero")
    assert stack.static_airlines == ("Cessna 172", "Boeing 737")

    # Rebuilds move only the dynamic layers; statics ride along unchanged.
    rebuilt = mgr.update(callsign="N532SL")
    assert rebuilt.static_atc == stack.static_atc
    assert rebuilt.static_airlines == stack.static_airlines
    assert rebuilt.callsign == "N532SL"
