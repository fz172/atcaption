"""Tests for the shared-module reuse loader (REQUIREMENTS §7, B10 strategy)."""

from __future__ import annotations

import pytest

from atcaption_daemon import shared


def test_post_normalize_via_shared():
    # Same behavior as calling the shared package directly (verified manually:
    # 'Maintain two seven zero.' -> 'maintain 270.').
    out = shared.post_normalize("Maintain two seven zero.")
    assert "270" in out


def test_guard_transcript_available():
    # guard_transcript returns (cleaned_text, truncated). Clean text must
    # pass through unchanged with truncated=False.
    cleaned, truncated = shared.guard_transcript("N532SL, runway 32L.")
    assert cleaned == "N532SL, runway 32L."
    assert truncated is False
    # A repetition loop must be truncated.
    cleaned, truncated = shared.guard_transcript("way point delta delta delta delta delta delta delta delta delta")
    assert truncated is True
    assert cleaned.count("delta") < 9


def test_airports_module_available():
    mod = shared.airports_module()
    for name in ("load_airport_index", "find_airports_near", "hotword_phrase"):
        assert hasattr(mod, name), f"airports module missing {name}"


def test_wer_module_available():
    # P2.3: the frozen WER scoring path (training/benchmarks methodology)
    mod = shared.wer_module()
    for name in ("score_wer", "eval_normalize_words", "levenshtein", "extract_numbers", "extract_callsigns"):
        assert hasattr(mod, name), f"wer module missing {name}"


def test_score_wer_via_shared():
    # ATC harmonization makes format noise vanish: spoken == digits
    assert shared.score_wer("climb two zero thousand", "climb 20000") == 0.0
    assert shared.score_wer("runway two seven left", "runway 27 left") == 0.0
    # one substitution out of three reference words
    assert shared.score_wer("alpha bravo charlie", "alpha bravo delta") == pytest.approx(1 / 3)
    # empty-reference conventions
    assert shared.score_wer("", "") == 0.0
    assert shared.score_wer("", "extra words") == 1.0
    # NATO spelling aliases are harmonized on both sides
    assert shared.score_wer("november niner juliett xray", "november nine juliet xray") == 0.0
    # Display altimeter decimals ('30.18') match 4-digit ATC notation ('3018')
    assert shared.score_wer("altimeter 3018", "altimeter 30.18") == 0.0
    assert shared.score_wer("altimeter 29.92", "altimeter 2992") == 0.0
    mod = shared.wer_module()
    assert mod.extract_numbers("altimeter 30.18") == ["3018"]
    with mod.atc_normalization(False):
        assert mod.eval_normalize_words("altimeter 30.18") == ["altimeter", "3018"]
        assert mod.extract_numbers("altimeter 30.18") == ["3018"]
    # Non-altimeter decimals remain untouched
    assert mod.extract_numbers("frequency 128.50") == ["128.50"]
    assert mod.extract_numbers("temperature 29.92") == ["29.92"]


def test_load_unknown_module_raises():
    with pytest.raises(KeyError):
        shared.load("nonexistent_module")


def test_normalize_teens_followed_by_digits():
    assert shared.post_normalize("Twelve five") == "12 5"
    assert shared.post_normalize("Eleven eight") == "11 8"
    assert shared.post_normalize("Fifteen zero") == "15 0"
    assert shared.post_normalize("Twenty five") == "25"
    assert shared.post_normalize("Fifteen hundred") == "1500"
    assert shared.post_normalize("Ten thousand") == "10000"


def test_airports_haversine_antipodal_clamp():
    import math

    mod = shared.airports_module()
    d = mod.haversine_km(0.0, 0.0, 0.0, 180.0)
    assert d == pytest.approx(math.pi * mod.EARTH_RADIUS_KM, rel=1e-6)


def test_wer_atc_normalization_thread_safe():
    import threading

    mod = shared.wer_module()
    barrier = threading.Barrier(2)
    other_thread_saw: list[list[str]] = []

    def worker():
        barrier.wait()
        # Should not be clobbered by main thread's context manager.
        other_thread_saw.append(mod.eval_normalize_words("runway two seven"))

    t = threading.Thread(target=worker)
    t.start()
    with mod.atc_normalization(False):
        barrier.wait()
        assert mod.eval_normalize_words("runway two seven") == ["runway", "two", "seven"]
    t.join()
    assert other_thread_saw == [["runway", "27"]]


def test_wer_load_sibling_reuses_shared_normalize(monkeypatch):
    import sys

    mod = shared.wer_module()
    norm = shared.load("normalize")
    monkeypatch.setitem(sys.modules, "atcaption_shared_normalize", norm)
    # Force fallback import path by simulating missing atcaption package import
    import importlib.util
    from pathlib import Path

    wer_path = Path(mod.__file__)
    spec = importlib.util.spec_from_file_location("_test_wer_isolated", wer_path)
    assert spec and spec.loader
    real_import = __builtins__["__import__"] if isinstance(__builtins__, dict) else __builtins__.__import__

    def fake_import(name, globals=None, locals=None, fromlist=(), level=0):
        if name == "atcaption.normalize":
            raise ImportError("simulated missing root pkg")
        return real_import(name, globals, locals, fromlist, level)

    monkeypatch.setattr("builtins.__import__", fake_import)
    isolated = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(isolated)
    assert isolated.normalize_atc is norm.normalize_atc


def test_postprocess_module_isolated_b10_load(monkeypatch):
    import importlib.util
    import sys
    from pathlib import Path

    pp = shared.postprocess_module()
    init_path = Path(pp.__file__)
    assert init_path.name == "__init__.py"
    # Verify isolated package load (simulating Pi B10 without installed atcaption)
    pkg_name = "_test_isolated_postprocess"
    spec = importlib.util.spec_from_file_location(
        pkg_name,
        init_path,
        submodule_search_locations=[str(init_path.parent)],
    )
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, pkg_name, mod)
    spec.loader.exec_module(mod)
    assert "awos_dewpoint" in mod.list_plugins()
    assert mod.run_postprocess("altimeter 3029", mode="display") == "Altimeter 30.29"


def test_postprocess_strategy1_and_strategy2_via_shared_loader(monkeypatch):
    import importlib
    import sys
    from pathlib import Path

    # Strategy 1: normal import must resolve atcaption.postprocess (not .__init__).
    pp = shared.postprocess_module()
    assert pp.__name__ == "atcaption.postprocess"

    # Strategy 2: simulate Pi venv where `atcaption.*` is not installed; load via src_dir.
    repo_src = Path(pp.__file__).resolve().parents[2]
    assert (repo_src / "atcaption" / "postprocess" / "__init__.py").is_file()

    real_import_module = importlib.import_module

    def blocked_import(name: str, package: str | None = None):
        if name == "atcaption" or name.startswith("atcaption."):
            raise ImportError(f"simulated missing atcaption distribution: {name}")
        return real_import_module(name, package)

    shared._load_module.cache_clear()
    monkeypatch.setattr(importlib, "import_module", blocked_import)
    sys.modules.pop("atcaption_shared_postprocess", None)
    try:
        loaded = shared._load_module("postprocess", str(repo_src))
        plugins = loaded.list_plugins()
        for expected in (
            "awos_dewpoint",
            "adsb_callsign_cleanup",
            "callsign_taxiway_compact",
            "frequency_validator",
            "atc_phrase_cleanup",
        ):
            assert expected in plugins
        assert (
            loaded.run_postprocess("Cessna 6539 Hotel, altimeter 3029", mode="display")
            == "Cessna 6539H, altimeter 30.29"
        )
    finally:
        sys.modules.pop("atcaption_shared_postprocess", None)
        shared._load_module.cache_clear()
