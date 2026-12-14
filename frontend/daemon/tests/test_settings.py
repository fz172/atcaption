"""P1.8 tests: settings store (REQUIREMENTS §7.2, §10, B1).

Done-when: a SIGKILL during write leaves old-or-new, never corrupt (simulated
by failing the atomic rename); settings restored at boot; corrupt file →
defaults + diagnostics flag.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from atcaption_daemon.settings import SETTINGS_VERSION, Settings, SettingsStore


@pytest.fixture
def store_path(tmp_path) -> Path:
    return tmp_path / "settings.json"


# ---------------------------------------------------------------------------
# load: first boot, roundtrip, corrupt handling
# ---------------------------------------------------------------------------


def test_first_boot_defaults(store_path):
    store = SettingsStore(store_path)
    s = store.load()
    assert s == Settings()  # all defaults
    assert s.radius_nm == 50.0 and s.squelch == 0.0063 and s.font_size == 24
    assert s.logging_enabled is True
    assert store.corrupt is False  # missing file ≠ corrupt
    assert store.last_load_error is None


def test_roundtrip_apply_and_reload(store_path):
    store = SettingsStore(store_path)
    store.load()
    new = store.apply(
        location_ident="KPHF",
        lat=37.13,
        lon=-76.49,
        radius_nm=75,
        callsign="n717dc",
        squelch=0.05,
        logging_enabled=True,
        audio_device="plugdev",
        font_size=20,
    )
    assert new.callsign == "N717DC"  # sanitized
    assert store_path.is_file()

    reloaded = SettingsStore(store_path).load()
    assert reloaded == new
    doc = json.loads(store_path.read_text())
    assert doc["v"] == SETTINGS_VERSION
    assert doc["radius_nm"] == 75


def test_corrupt_json_falls_back_to_defaults_with_flag(store_path):
    store_path.write_text("{corrupt!! not json")
    store = SettingsStore(store_path)
    s = store.load()
    assert s == Settings()
    assert store.corrupt is True
    assert "malformed JSON" in store.last_load_error


def test_truncated_write_falls_back(store_path):
    """Torn file (power loss mid-write, pre-fix scenario) → defaults, not death."""
    store = SettingsStore(store_path)
    store.load()
    store.apply(radius_nm=99, font_size=30)
    full = store_path.read_text()
    store_path.write_text(full[: len(full) // 2])  # simulate torn write
    reloaded = SettingsStore(store_path).load()
    assert reloaded == Settings()
    # load() is read-only: the torn file is left for forensics/diagnostics.
    assert store_path.read_text() == full[: len(full) // 2]


def test_wrong_version_and_shape(store_path):
    store_path.write_text(json.dumps({"v": 999, "radius_nm": 10}))
    store = SettingsStore(store_path)
    assert store.load() == Settings()
    assert store.corrupt and "version" in store.last_load_error

    store_path.write_text(json.dumps([1, 2, 3]))
    store2 = SettingsStore(store_path)
    assert store2.load() == Settings()
    assert store2.corrupt


def test_unknown_keys_ignored_lenient(store_path):
    store_path.write_text(
        json.dumps({"v": SETTINGS_VERSION, "radius_nm": 60, "future_field": {"a": 1}})
    )
    store = SettingsStore(store_path)
    s = store.load()
    assert s.radius_nm == 60  # known key kept
    assert not hasattr(s, "future_field")


# ---------------------------------------------------------------------------
# atomicity (the done-when)
# ---------------------------------------------------------------------------


def test_failed_rename_leaves_old_file_intact(store_path, monkeypatch):
    """SIGKILL-power-loss simulation: rename fails → old content survives, no tmp litter."""
    store = SettingsStore(store_path)
    store.load()
    store.apply(radius_nm=42)
    before = store_path.read_text()

    def boom(*args, **kwargs):
        raise OSError("simulated power loss")

    monkeypatch.setattr(os, "replace", boom)
    with pytest.raises(OSError):
        store.apply(radius_nm=77)
    monkeypatch.undo()

    # old file untouched, loadable, and holding the pre-failure values
    reloaded = SettingsStore(store_path).load()
    assert reloaded.radius_nm == 42
    assert store_path.read_text() == before
    # no temp files left behind
    leftovers = [p for p in store_path.parent.iterdir() if ".tmp." in p.name]
    assert leftovers == []


def test_save_creates_missing_parent(tmp_path):
    path = tmp_path / "deep" / "nested" / "settings.json"
    store = SettingsStore(path)
    store.load()
    store.apply(font_size=18)
    assert SettingsStore(path).load().font_size == 18


# ---------------------------------------------------------------------------
# validation / clamping (§7.2 tolerance)
# ---------------------------------------------------------------------------


def test_clamping_and_validation(store_path):
    store = SettingsStore(store_path)
    store.load()
    s = store.apply(radius_nm=0.1)  # below floor → clamp to 20 (range 20–100)
    assert s.radius_nm == 20.0
    s = store.apply(radius_nm=1e9)  # above ceiling → 100
    assert s.radius_nm == 100.0
    s = store.apply(radius_nm=10)  # inside old range, below new floor
    assert s.radius_nm == 20.0
    s = store.apply(squelch=5.0)  # above (0,1] → 1.0
    assert s.squelch == 1.0
    s = store.apply(squelch=-1)  # below → floor
    assert s.squelch == 0.0005
    s = store.apply(font_size=999)
    assert s.font_size == 34
    s = store.apply(font_size=4)
    assert s.font_size == 18
    s = store.apply(font_size="huge")
    assert s.font_size == 24  # unparseable → default, never a crash


def test_half_present_coords_dropped(store_path):
    store_path.write_text(
        json.dumps({"v": SETTINGS_VERSION, "lat": 37.0})  # lon missing
    )
    s = SettingsStore(store_path).load()
    assert s.lat is None and s.lon is None


def test_out_of_range_coords_dropped(store_path):
    store_path.write_text(
        json.dumps({"v": SETTINGS_VERSION, "lat": 999.0, "lon": -76.0})
    )
    s = SettingsStore(store_path).load()
    # lat out of range → dropped; the remaining lon is a half-present pair →
    # also dropped (§7.2 tolerance: never persist garbage coordinates).
    assert s.lat is None and s.lon is None


def test_strict_bool_logging(store_path):
    store_path.write_text(json.dumps({"v": SETTINGS_VERSION, "logging_enabled": "false"}))
    s = SettingsStore(store_path).load()
    assert s.logging_enabled is True  # string "false" is not a strict bool (§7.1 convention)

    store_path.write_text(json.dumps({"v": SETTINGS_VERSION, "logging_enabled": False}))
    s_off = SettingsStore(store_path).load()
    assert s_off.logging_enabled is False


def test_apply_rejects_unknown_keys(store_path):
    store = SettingsStore(store_path)
    store.load()
    with pytest.raises(ValueError, match="unknown settings keys"):
        store.apply(radius_nm=60, typo_field=1)


def test_overlong_callsign_rejected_not_truncated(store_path):
    store = SettingsStore(store_path)
    store.load()
    s = store.apply(callsign="A" * 17)
    assert s.callsign == ""  # rejected → unset (stack would reject it at request time too)
    s = store.apply(callsign="Speedbird 123")
    assert s.callsign == "SPEEDBIRD 123"


def test_concurrent_apply_does_not_collide_on_temp_file(store_path):
    import threading

    store = SettingsStore(store_path)
    store.load()
    errors: list[BaseException] = []

    def worker(idx: int) -> None:
        try:
            for j in range(15):
                store.apply(radius_nm=20 + ((idx * 15 + j) % 81))
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10)
        assert not t.is_alive()
    assert errors == []
    reloaded = SettingsStore(store_path).load()
    assert not store.corrupt
    assert 20.0 <= reloaded.radius_nm <= 100.0
    assert list(store_path.parent.glob("*.tmp.*")) == []
