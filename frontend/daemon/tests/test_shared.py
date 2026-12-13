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
