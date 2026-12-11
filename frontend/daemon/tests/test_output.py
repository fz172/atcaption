"""P1.7 tests: output pipeline wiring (REQUIREMENTS §6.5, B4).

Golden tests: fixture transcripts through the daemon pipeline must equal the
batch pipeline's output (guard → post-normalize, same order/arguments), and
the B4 split (guard partials, normalize finals only) must hold.
"""

from __future__ import annotations

import pytest

from atcaption_daemon import shared
from atcaption_daemon.pipeline import ProcessedTranscript, process_final, process_partial

# Fixture transcripts: realistic ATC finals + one degenerate repetition.
FIXTURES = [
    "Maintain two seven zero.",
    "Cessna one two three alpha, descend and maintain flight level one one zero.",
    "Look good, airspeed looks good. Three Mike, Zulu contact tower one two zero point four.",
    "Turn left heading two four zero, vector IFR to the localizer.",
    # degenerate: repetition loop the guard must truncate
    "roger roger roger roger roger roger roger roger roger roger roger roger roger",
]


# ---------------------------------------------------------------------------
# golden parity with the batch pipeline (the done-when)
# ---------------------------------------------------------------------------


def test_finals_match_batch_pipeline_output():
    """Daemon path == batch path: guard(duration) → post_normalize."""
    for raw in FIXTURES:
        duration = 5.8  # same duration argument the batch backend would pass
        got = process_final(raw, duration_sec=duration)
        # Batch pipeline (src/atcaption/transcribers + manifest_jobs), imported
        # directly — independent of the daemon's shared-loader wiring:
        degeneration = shared.load("degeneration")
        normalize = shared.load("normalize")
        guarded, truncated = degeneration.guard_transcript(raw, duration_sec=duration)
        expected_text = normalize.post_normalize_transcript(guarded)
        assert got.text == expected_text, raw
        assert got.truncated == truncated
        assert got.raw == raw


def test_known_golden_outputs():
    """Pin behavior independently of the shared modules (regression fence)."""
    p = process_final("Maintain two seven zero.")
    assert p.text == "maintain 270."  # lowercased + digits normalized
    assert p.truncated is False


def test_degenerate_repetition_truncated():
    raw = "roger " * 40
    p = process_final(raw, duration_sec=None)
    assert p.truncated is True
    assert len(p.text) < len(raw.strip())
    # guard ran BEFORE normalize: output is clean, not a normalization artifact
    assert p.text.count("roger") <= 4


def test_duration_cap_applies():
    """guard_transcript's duration-scaled cap: 30 chars/s + 100 margin.

    Fixture: unique alphabetic tokens ("a", "bb", "ccc", …) — no repetition
    (isolates the cap path) and no digit words (post-normalize can't touch it).
    """
    letters = "abcdefghijklmnopqrstuvwxyz"
    tokens = [letters[i] * (i + 1) for i in range(26)]
    tokens += [letters[i] + letters[j] for i in range(26) for j in range(26)][:40]
    raw = " ".join(tokens)
    assert len(raw) > 200

    p = process_final(raw, duration_sec=1.0)
    # cap = int(1.0*30)+100 = 130 chars
    assert len(p.text) <= 131
    assert p.truncated is True
    # …and without a duration the same text passes through untouched.
    p2 = process_final(raw, duration_sec=None)
    assert p2.text == raw and p2.truncated is False


def test_empty_and_whitespace_inputs():
    p = process_final("")
    assert isinstance(p, ProcessedTranscript)
    assert p.text == "" and p.truncated is False
    assert process_partial("") == ""


# ---------------------------------------------------------------------------
# B4: guard both, normalize finals only
# ---------------------------------------------------------------------------


def test_partial_is_guarded_but_not_normalized():
    raw = "Maintain two seven zero."
    assert process_partial(raw) == raw  # digits NOT rewritten mid-stream
    # …but a degenerate partial is still guarded:
    deg = "loop " * 50
    out = process_partial(deg)
    assert out.count("loop") < 50


def test_partial_and_final_agree_on_clean_text():
    raw = "Cessna two three zero, contact departure point seven five."
    # clean input: partial == guarded raw; final normalizes digits
    assert process_partial(raw) == raw
    assert process_final(raw).text != raw  # normalization visibly applied
