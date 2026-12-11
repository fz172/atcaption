"""Degeneration guards for autoregressive ASR output.

Greedy decoding — especially combined with shallow-fusion hotword biasing —
can fall into repetition attractor states: a short phrase repeats dozens to
hundreds of times and per-clip WER exceeds 1000%. Observed with CrispASR +
hotword files on garbled/low-SNR audio (v5 test split, Dec 2026). The
runtime's own knobs do NOT stop it: ``--frequency-penalty`` 0.0-4.0,
``--max-len``, and ``--no-fallback`` all produced byte-identical looping
output, so the guard must live client-side.

Strategy
--------
1. Repetition scan: find the earliest (start, period) where a word n-gram
   (period <= ``max_ngram``) repeats ``max_repeats``+ times consecutively and
   keep everything up to and including the FIRST occurrence — the first
   occurrence is usually real speech; the loop is everything after it.
   Threshold 4 lets legitimate short repeats through (pilots do say a phrase
   twice in one transmission; four-plus times within a <=15 s clip is not).
2. Length backstop: a duration-scaled character cap catches loops whose
   tokens vary (e.g. cycling numbers). Calibrated at ~2x the fastest human
   speech rate, so legitimate transcripts are never touched.

The module is backend-agnostic and stdlib-only.
"""

from __future__ import annotations

import wave
from pathlib import Path

# Characters per second ceiling: fastest human speech is ~18 chars/s incl.
# spaces; 30 leaves headroom for dense number talk without false positives.
_CHARS_PER_SEC = 30
_CHAR_MARGIN = 100


def audio_duration_sec(wav_path: Path | str) -> float | None:
    """Best-effort audio duration via the stdlib ``wave`` module.

    Returns None for non-PCM or unreadable files (callers then skip the
    length backstop; the repetition scan still applies).
    """
    try:
        with wave.open(str(wav_path), "rb") as w:
            rate = w.getframerate()
            return w.getnframes() / rate if rate else None
    except Exception:
        return None


def truncate_repetition(
    text: str,
    max_repeats: int = 4,
    max_ngram: int = 8,
) -> tuple[str, bool]:
    """Cut a repetition loop out of ``text``.

    Returns ``(cleaned_text, truncated)``. When truncated, the first
    occurrence of the looping n-gram is kept and everything after it is
    dropped.
    """
    tokens = text.split()
    n = len(tokens)
    best: int | None = None  # keep-length in tokens
    max_p = min(max_ngram, n // max_repeats)
    for p in range(1, max_p + 1):
        i = 0
        while i + p * max_repeats <= n:
            unit = tokens[i:i + p]
            reps = 1
            j = i + p
            while j + p <= n and tokens[j:j + p] == unit:
                reps += 1
                j += p
            if reps >= max_repeats:
                cut = i + p  # keep through the first occurrence
                if best is None or cut < best:
                    best = cut
                i = j  # skip past this block and keep scanning
            else:
                i += 1
    if best is None or best >= n:
        return text, False
    return " ".join(tokens[:best]), True


def guard_transcript(
    text: str,
    duration_sec: float | None = None,
    max_repeats: int = 4,
    max_ngram: int = 8,
) -> tuple[str, bool]:
    """Apply repetition truncation + duration-scaled length cap.

    Returns ``(cleaned_text, truncated)``.
    """
    cleaned, truncated = truncate_repetition(text, max_repeats, max_ngram)
    if duration_sec is not None:
        cap = int(duration_sec * _CHARS_PER_SEC) + _CHAR_MARGIN
        if len(cleaned) > cap:
            cut = cleaned.rfind(" ", 0, cap)
            cleaned = cleaned[:cut] if cut > 0 else cleaned[:cap]
            truncated = True
    return cleaned, truncated
