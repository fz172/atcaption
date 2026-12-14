"""P1.6 tests: airport overlay generator (REQUIREMENTS §8).

Runs against the real ``config/airport_coords.csv`` index (loads in ~0.1 s)
and checks parity with ``frontend/tools/find_airports.py`` semantics:
same type filter, same spoken-name casing, nm→km conversion at the call
site (B5), deterministic overlay ids.
"""

from __future__ import annotations

import pytest

from atcaption_daemon.hotwords import overlay as ov

INDEX_FILE = ov.AIRPORT_INDEX_FILE

pytestmark = pytest.mark.skipif(
    not INDEX_FILE.is_file(), reason=f"airport index not built: {INDEX_FILE}"
)


@pytest.fixture(scope="module")
def env():
    mod = ov.find_airports_module()
    records = mod.load_airport_index(INDEX_FILE)
    kphf = ov.find_by_ident(records, "KPHF")
    assert kphf is not None
    return mod, records, kphf


# ---------------------------------------------------------------------------
# ident lookup (set_location validation path)
# ---------------------------------------------------------------------------


def test_find_by_ident_case_and_space_insensitive(env):
    _, records, kphf = env
    for query in ("KPHF", "kphf", "  kphf ", "Kphf"):
        assert ov.find_by_ident(records, query) is kphf


def test_find_by_ident_supports_both_icao_and_faa_codes(env):
    _, records, _ = env
    ke16 = ov.find_by_ident(records, "KE16")
    assert ke16 is not None
    assert ke16.name == "San Martin Airport"
    assert ov.find_by_ident(records, "E16") is ke16
    assert ov.find_by_ident(records, "e16") is ke16

    kpao = ov.find_by_ident(records, "KPAO")
    assert kpao is not None
    assert ov.find_by_ident(records, "PAO") is kpao

    ksql = ov.find_by_ident(records, "KSQL")
    assert ksql is not None
    assert ov.find_by_ident(records, "SQL") is ksql

    panc = ov.find_by_ident(records, "PANC")
    assert panc is not None
    assert ov.find_by_ident(records, "ANC") is panc

    k00a = ov.find_by_ident(records, "K00A")
    assert k00a is not None and k00a.ident == "00A"
    assert ov.find_by_ident(records, "00A") is k00a


def test_find_by_ident_rejects_invalid(env):
    _, records, _ = env
    assert ov.find_by_ident(records, "KXYZ") is None
    assert ov.find_by_ident(records, "NOTANAIRPORT") is None
    assert ov.find_by_ident(records, "") is None
    assert ov.find_by_ident(records, "   ") is None
    assert ov.find_by_ident(records, None) is None  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# overlay generation
# ---------------------------------------------------------------------------


def test_overlay_finds_expected_airports_title_cased(env):
    mod, records, kphf = env
    o = ov.generate_overlay(mod, records, lat=kphf.lat, lon=kphf.lon, radius_nm=50)
    assert len(o.phrases) > 0
    # Title-Cased spoken names (§8) — every word starts uppercase.
    for phrase in o.phrases:
        for word in phrase.split(" "):
            assert word[0].isupper(), phrase
    # KPHF's own area must include Langley AFB within 50 nm.
    assert any("Langley" in p for p in o.phrases)


def test_overlay_matches_find_airports_tool_logic(env):
    """Parity: identical to calling the shared module the way the tool does."""
    mod, records, kphf = env
    radius_nm = 40
    o = ov.generate_overlay(mod, records, lat=kphf.lat, lon=kphf.lon, radius_nm=radius_nm)
    expected_hits = mod.find_airports_near(
        records, kphf.lat, kphf.lon, radius_nm * ov.KM_PER_NM, ov.DEFAULT_TOP_K,
        types=ov.DEFAULT_TYPES,
    )
    expected = tuple(mod.hotword_phrase(rec.spoken_name) for rec, _ in expected_hits)
    assert o.phrases == expected


def test_nm_conversion_is_exact(env):
    """B5: 1 nm = 1.852 km — overlay(nm) == near(km = nm*1.852), same filter."""
    mod, records, kphf = env
    a = ov.generate_overlay(mod, records, lat=kphf.lat, lon=kphf.lon, radius_nm=25)
    b_hits = mod.find_airports_near(
        records, kphf.lat, kphf.lon, 25 * ov.KM_PER_NM, ov.DEFAULT_TOP_K, types=ov.DEFAULT_TYPES
    )
    b = tuple(mod.hotword_phrase(rec.spoken_name) for rec, _ in b_hits)
    assert a.phrases == b
    assert ov.KM_PER_NM == pytest.approx(1.852)


def test_heliports_excluded_by_default(env):
    """The index carries ~8 k heliports; the default filter drops them (§8)."""
    mod, records, kphf = env
    o = ov.generate_overlay(mod, records, lat=kphf.lat, lon=kphf.lon, radius_nm=50)
    # Default-filtered ground truth (same call the tool makes):
    filtered_hits = mod.find_airports_near(
        records, kphf.lat, kphf.lon, 50 * ov.KM_PER_NM, ov.DEFAULT_TOP_K, types=ov.DEFAULT_TYPES
    )
    filtered = {mod.hotword_phrase(rec.spoken_name) for rec, _ in filtered_hits}
    # Every overlay phrase must come from a default-type record …
    assert set(o.phrases) <= filtered
    # … and unfiltered search at this location does surface heliports, so the
    # filter is actually doing something here.
    all_hits = mod.find_airports_near(
        records, kphf.lat, kphf.lon, 50 * ov.KM_PER_NM, 200, types=None
    )
    assert any(rec.type == "heliport" for rec, _ in all_hits)


def test_top_k_caps_overlay(env):
    mod, records, kphf = env
    o = ov.generate_overlay(mod, records, lat=kphf.lat, lon=kphf.lon, radius_nm=100, top_k=3)
    assert len(o.phrases) == 3


def test_rejects_bad_radius(env):
    mod, records, kphf = env
    with pytest.raises(ValueError):
        ov.generate_overlay(mod, records, lat=kphf.lat, lon=kphf.lon, radius_nm=0)
    with pytest.raises(ValueError):
        ov.generate_overlay(mod, records, lat=999, lon=kphf.lon, radius_nm=10)


# ---------------------------------------------------------------------------
# overlay identity (diagnostics, §8)
# ---------------------------------------------------------------------------


def test_overlay_id_deterministic_and_sensitive(env):
    mod, records, kphf = env
    a = ov.generate_overlay(mod, records, lat=kphf.lat, lon=kphf.lon, radius_nm=50, generated_at=1.0)
    b = ov.generate_overlay(mod, records, lat=kphf.lat, lon=kphf.lon, radius_nm=50, generated_at=2.0)
    assert a.overlay_id == b.overlay_id  # content-hash: timestamp excluded
    c = ov.generate_overlay(mod, records, lat=kphf.lat, lon=kphf.lon, radius_nm=51, generated_at=1.0)
    assert c.overlay_id != a.overlay_id  # radius change → new id
    d = ov.generate_overlay(mod, records, lat=kphf.lat + 0.5, lon=kphf.lon, radius_nm=50)
    assert d.overlay_id != a.overlay_id  # location change → new id
    assert len(a.overlay_id) == 12


def test_bbox_prefilter_matches_bruteforce_at_high_lat_and_antimeridian(env):
    """Bounding-box prefilter must return exact brute-force haversine matches everywhere."""
    mod, records, kphf = env

    def brute_force(lat: float, lon: float, radius_km: float, top_k: int):
        hits = []
        for rec in records:
            if rec.type not in ov.DEFAULT_TYPES:
                continue
            d = mod.haversine_km(lat, lon, rec.lat, rec.lon)
            if d <= radius_km:
                hits.append((rec, d))
        hits.sort(key=lambda t: t[1])
        seen: set[str] = set()
        out = []
        for rec, d in hits:
            k = rec.spoken_name.lower()
            if k in seen:
                continue
            seen.add(k)
            out.append((rec, d))
            if len(out) >= top_k:
                break
        return out

    # KPHF (mid-lat), Fairbanks (high-lat), Adak & antimeridian wrap
    for lat, lon, r_km in [
        (kphf.lat, kphf.lon, 92.6),
        (64.815, -147.856, 185.2),
        (51.88, -176.65, 300.0),
        (51.88, 179.9, 500.0),
    ]:
        got = mod.find_airports_near(records, lat, lon, r_km, 25, types=ov.DEFAULT_TYPES)
        exp = brute_force(lat, lon, r_km, 25)
        assert [r.ident for r, _ in got] == [r.ident for r, _ in exp]
