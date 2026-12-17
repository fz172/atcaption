"""Frozen WER scoring path for ATC transcripts (shared; pure stdlib).

Single source of truth for the benchmark WER methodology, extracted from
``training/eval.py`` so every consumer scores identically:

* ``training.eval`` re-exports these names (its report pipeline is unchanged),
* the Pi daemon reaches them through ``atcaption_daemon.shared`` (P2.3
  regression suite — REQUIREMENTS §11.2/§15) without installing the heavy
  root distribution (§12.4/B10: this module and its one dependency,
  ``atcaption.normalize``, are pure stdlib).

Methodology: lowercase + whitespace/tag normalization, word aliases
(NATO spelling variants), ATC-domain harmonization (spoken numbers →
digits — see :func:`atcaption.normalize.normalize_atc`), digit/letter
splitting, then Levenshtein distance over the token lists. Corpus WER is
Σ word errors / Σ reference words (corpus-level, not mean-of-clip-WER).
"""

from __future__ import annotations

import re
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar

try:  # normal import (dev checkout / installed shared subset)
    from atcaption.normalize import normalize_atc, normalize_transcript
except ImportError:  # pragma: no cover — file-based fallback (Pi prod, §12.4/B10)

    def _load_sibling():
        """Load ``atcaption.normalize`` from the same src/ tree as this file.

        The daemon's shared loader (``atcaption_daemon.shared``) file-loads
        individual modules on the Pi, where the ``atcaption`` *distribution*
        is not installed; sibling imports must resolve against this file's
        own location instead.
        """
        existing = sys.modules.get("atcaption_shared_normalize")
        if existing is not None:
            return existing

        import importlib.util
        from pathlib import Path

        path = Path(__file__).resolve().parent / "normalize.py"
        spec = importlib.util.spec_from_file_location("atcaption_shared_normalize", path)
        if spec is None or spec.loader is None:
            raise ImportError(f"cannot load sibling normalize.py from {path}")
        mod = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = mod
        spec.loader.exec_module(mod)
        return mod

    _norm = _load_sibling()
    normalize_atc = _norm.normalize_atc
    normalize_transcript = _norm.normalize_transcript

__all__ = [
    "set_atc_normalization",
    "atc_normalization",
    "levenshtein",
    "normalize_text_common",
    "eval_normalize_words",
    "extract_numbers",
    "collapse_spoken_digits",
    "extract_callsigns",
    "score_wer",
]

# Whether the shared scoring path applies ATC-domain harmonization
# (normalize_atc: spoken-number conversion + known mishearing fixes) to both
# reference and hypothesis. Default ON: the current scorer methodology, under
# which benchmarks/*/baselines/normalized/ reports were produced. The frozen
# pre-normalization baselines in benchmarks/*/baselines/ were scored with it
# OFF; scripts/rescore_pred.py reproduces either methodology over a pred CSV.
_ATC_NORMALIZATION = True
_ATC_NORM_OVERRIDE: ContextVar[bool | None] = ContextVar("_atc_norm_override", default=None)


def _atc_norm_enabled() -> bool:
    override = _ATC_NORM_OVERRIDE.get()
    return _ATC_NORMALIZATION if override is None else override


def set_atc_normalization(enabled: bool) -> None:
    """Globally enable/disable ATC-domain harmonization in the scoring path."""
    global _ATC_NORMALIZATION
    _ATC_NORMALIZATION = bool(enabled)


@contextmanager
def atc_normalization(enabled: bool) -> Iterator[None]:
    """Context-managed ATC-domain harmonization override (thread/async safe)."""
    token = _ATC_NORM_OVERRIDE.set(bool(enabled))
    try:
        yield
    finally:
        _ATC_NORM_OVERRIDE.reset(token)


_DIGIT_COMMA_RE = re.compile(r"(?<=\d),(?=\d)")
_DIGIT_HYPHEN_RE = re.compile(r"(?<=\d)-(?=\d)")
_ALTIMETER_DECIMAL_RE = re.compile(r"\b(altimeter[,:\s]+(?:is\s+)?(?:2[89]|3[01]))\.(\d{2})\b")
_DIGIT_LETTER_JOIN_RE = re.compile(r"(?<=\d)(?=[a-z])|(?<=[a-z])(?=\d)")
_NUMBER_TOKEN_RE = re.compile(r"\d+(?:\.\d+)?")

_WORD_ALIASES = {
    "juliett": "juliet",
    "alfa": "alpha",
    "niner": "nine",
    "x-ray": "xray",
    "run-up": "runup",
    "san martín": "san martin",
    "martín": "martin",
}

_SPOKEN_DIGITS = {
    "zero": "0",
    "oh": "0",
    "one": "1",
    "two": "2",
    "three": "3",
    "four": "4",
    "five": "5",
    "six": "6",
    "seven": "7",
    "eight": "8",
    "nine": "9",
}

_NATO_PHONETICS = {
    "alpha",
    "bravo",
    "charlie",
    "delta",
    "echo",
    "foxtrot",
    "golf",
    "hotel",
    "india",
    "juliet",
    "kilo",
    "lima",
    "mike",
    "november",
    "oscar",
    "papa",
    "quebec",
    "romeo",
    "sierra",
    "tango",
    "uniform",
    "victor",
    "whiskey",
    "xray",
    "yankee",
    "zulu",
}

_CALLSIGN_DIGIT_STOP_WORDS = {"weather", "observation", "time"}


def levenshtein(seq_a: list[str], seq_b: list[str]) -> int:
    """Edit distance between two token sequences."""
    if not seq_a:
        return len(seq_b)
    if not seq_b:
        return len(seq_a)
    dp = list(range(len(seq_b) + 1))
    for item_a in seq_a:
        prev = dp[0]
        dp[0] += 1
        for j, item_b in enumerate(seq_b, start=1):
            cur = dp[j]
            if item_a == item_b:
                dp[j] = prev
            else:
                dp[j] = 1 + min(prev, dp[j], dp[j - 1])
            prev = cur
    return dp[-1]


def normalize_text_common(text: str) -> str:
    """Shared pre-tokenization normalization (aliases + digit cleanup + ATC harmonization)."""
    s = normalize_transcript(text).lower()
    for src, dst in _WORD_ALIASES.items():
        s = s.replace(src, dst)
    s = _DIGIT_COMMA_RE.sub("", s)
    s = _DIGIT_HYPHEN_RE.sub("", s)
    # ATC domain harmonization (spoken numbers -> digits, known mishearings).
    # Applied inside the shared scorer path, so reference and hypothesis both
    # get it: format differences vanish, genuine recognition errors remain.
    if _atc_norm_enabled():
        s = normalize_atc(s)
    s = _ALTIMETER_DECIMAL_RE.sub(r"\1\2", s)
    return s


def eval_normalize_words(text: str) -> list[str]:
    """Tokenize text into normalized alphanumeric words for WER scoring."""
    s = normalize_text_common(text)
    s = _DIGIT_LETTER_JOIN_RE.sub(" ", s)
    return re.findall(r"[a-z0-9]+", s)


def extract_numbers(text: str) -> list[str]:
    """Extract numeric tokens (including decimals like 30.18 or 2.7)."""
    s = normalize_text_common(text)
    return _NUMBER_TOKEN_RE.findall(s)


def collapse_spoken_digits(words: list[str]) -> list[str]:
    """Collapse contiguous spoken digits (e.g. 'zero zero zulu' -> ['00', 'zulu'])."""
    out: list[str] = []
    i = 0
    while i < len(words):
        if words[i] in _SPOKEN_DIGITS:
            buf = [_SPOKEN_DIGITS[words[i]]]
            j = i + 1
            while j < len(words) and words[j] in _SPOKEN_DIGITS:
                buf.append(_SPOKEN_DIGITS[words[j]])
                j += 1
            # Only collapse when followed by a NATO phonetic word (likely a callsign)
            if j < len(words) and words[j] in _NATO_PHONETICS:
                out.append("".join(buf))
                i = j
                continue
        out.append(words[i])
        i += 1
    return out


def extract_callsigns(text: str) -> list[str]:
    """Extract US GA callsign spans (digits + 1-3 NATO phonetic words)."""
    words = collapse_spoken_digits(eval_normalize_words(text))
    callsigns: list[str] = []
    i = 0
    while i < len(words):
        tok = words[i]
        if tok.isdigit() and 1 <= len(tok) <= 4 and i + 1 < len(words) and words[i + 1] in _NATO_PHONETICS:
            j = i + 1
            while j < len(words) and words[j] in _NATO_PHONETICS and (j - i) <= 3:
                j += 1
            phonetics = words[i + 1 : j]
            next_word = words[j] if j < len(words) else ""
            # Skip UTC timestamps like "1807 zulu weather"
            if len(tok) == 4 and phonetics == ["zulu"] and next_word in _CALLSIGN_DIGIT_STOP_WORDS:
                i = j
                continue
            callsigns.append(" ".join([tok, *phonetics]))
            i = j
            continue
        i += 1
    return callsigns


def score_wer(reference: str, hypothesis: str) -> float:
    """Word error rate of ``hypothesis`` against ``reference`` (0.0 = exact).

    Levenshtein distance over :func:`eval_normalize_words` tokens, divided by
    the reference word count (empty reference → 0.0 when the hypothesis is
    also empty, else 1.0·len(hyp)/len(hyp) shape — i.e. an empty reference
    with non-empty hypothesis scores 1.0 by the levenshtein convention).
    """
    ref_words = eval_normalize_words(reference)
    hyp_words = eval_normalize_words(hypothesis)
    err = levenshtein(ref_words, hyp_words)
    return err / len(ref_words) if ref_words else (0.0 if not hyp_words else 1.0)