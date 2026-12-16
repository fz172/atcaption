"""Deterministic ATC lexical mishearing fixes (pure stdlib)."""

from __future__ import annotations

import re

from ..base import BasePostProcessor, PostProcessContext, Stage

_NATO_WORDS = (
    "alfa", "alpha", "bravo", "charlie", "delta", "echo", "foxtrot", "golf",
    "hotel", "india", "juliett", "juliet", "kilo", "lima", "mike", "november",
    "oscar", "papa", "quebec", "romeo", "sierra", "tango", "uniform", "victor",
    "whiskey", "x-ray", "xray", "yankee", "zulu",
)
_NATO_ALT = "|".join(_NATO_WORDS)

# Deliberately high-precision generic ATC phraseology fixes (no airport/callsign
# specifics here — location-aware repairs belong in Stage.CONTEXT).
_LEXICAL_RULES: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\bhold(ing)? shore\b"), r"hold\1 short"),
    (re.compile(r"\bcontact hour\b"), "contact tower"),
    (re.compile(r"\btake off\b"), "takeoff"),
    (re.compile(r"\browing\b"), "runway"),
    (re.compile(r"\bvictim\b"), "victor"),
    (re.compile(r"\bfestival\b"), "cessna"),
    (re.compile(r"\b(?:for|so) snow\b"), "cessna"),
    # "hold short" misheard as "hotel" before runway/taxiway or "... contact"
    (re.compile(r"\bhotel\s+(runway\s+\d+|taxiway\s+[a-z]+)\b"), r"hold short \1"),
    (re.compile(r"\bhotel\s+([a-z]+\s+\d+)(?=\s+contact\b)"), r"hold short \1"),
    # "two <NATO> <NATO>" misheard as "to <NATO> <NATO>" (requires TWO NATO words
    # so "taxi to alpha" is never touched).
    (re.compile(rf"\bto\s+(?=(?:{_NATO_ALT})\s+(?:{_NATO_ALT})\b)"), "2 "),
    # Standard phraseology / cockpit checklist terms
    (re.compile(r"\b(left|right)\s+close\s+traffic\b"), r"\1 closed traffic"),
    (re.compile(r"\bclear\s+(to\s+land|for\s+takeoff|for\s+the\s+option)\b"), r"cleared \1"),
    (re.compile(r"\brunoff\s+checklist\b"), "run-up checklist"),
    (re.compile(r"\bfly\s+controls?\s+free\b"), "flight controls free"),
)


class AtcLexicalPlugin(BasePostProcessor):
    """Lowercase and apply high-precision ATC lexical mishearing fixes."""

    name = "atc_lexical"
    stage = Stage.LEXICAL
    order = 20
    modes = frozenset({"eval", "display"})

    def process(self, text: str, ctx: PostProcessContext) -> str:
        s = text.lower()
        for pattern, repl in _LEXICAL_RULES:
            s = pattern.sub(repl, s)
        return s


PLUGINS = (AtcLexicalPlugin(),)
