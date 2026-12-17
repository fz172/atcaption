"""Display formatting plugins for cockpit UI readability and highlighting."""

from __future__ import annotations

import re

from ..base import BasePostProcessor, PostProcessContext, Stage

_ALTIMETER_RE = re.compile(r"\baltimeter\s+(2[89]|3[01])(\d{2})\b", re.IGNORECASE)

_ALTITUDE_PRE_RE = re.compile(
    r"(\b(?:climb(?:\s+and\s+maintain)?|descend(?:\s+and\s+maintain)?|"
    r"maintain|altitude|passing|leaving|below|above)\s+)(\d{4,5})(?!\s*(?:zulu|rpm)\b)\b",
    re.IGNORECASE,
)
_ALTITUDE_FEET_RE = re.compile(r"\b(\d{4,5})(?=\s+feet\b)", re.IGNORECASE)

_FREQ_CUE_RE = re.compile(
    r"\b(contact|monitor|switch|over(?:\s+to)?|frequency|tower|ground|approach|departure|center|unicom|ctaf|atis)"
    r"((?:\s+[a-z]+){0,2}\s+)(\d{4,5})\b",
    re.IGNORECASE,
)
_FREQ_LEAD_RE = re.compile(r"^(\s*)(1[123]\d{3})(?=,)")

_ACRONYMS = (
    "atis", "awos", "asos", "ctaf", "ifr", "vfr", "ils", "rnav", "gps",
    "vhf", "rpm", "msl", "agl", "fbo", "notam", "metar", "taf", "unicom",
    "tbm", "rv",
)
_ACRONYM_RE = re.compile(r"\b(" + "|".join(_ACRONYMS) + r")\b", re.IGNORECASE)

_PROPER_WORDS = (
    "zulu", "celsius", "fahrenheit",
    "alfa", "alpha", "bravo", "charlie", "delta", "echo", "foxtrot", "golf",
    "hotel", "india", "juliett", "juliet", "kilo", "lima", "mike", "november",
    "oscar", "papa", "quebec", "romeo", "sierra", "tango", "uniform", "victor",
    "whiskey", "xray", "yankee",
    "cessna", "skyhawk", "cherokee", "piper", "cirrus", "beechcraft",
    "citabria", "citation", "sling", "mooney", "bonanza", "boeing", "airbus",
)
_PROPER_WORD_RE = re.compile(r"\b(" + "|".join(_PROPER_WORDS) + r")\b", re.IGNORECASE)
_XRAY_HYPHEN_RE = re.compile(r"\bx-ray\b", re.IGNORECASE)
_RUNWAY_WORD_RE = re.compile(r"\brunway(?=\s+\d)", re.IGNORECASE)
_RUNWAY_SUFFIX_RE = re.compile(r"\b(Runway\s+\d{1,2})([lrc])\b")

_PRONOUN_I_RE = re.compile(r"\bi(?=(?:'(?:m|ll|ve|d))?\b)")

_N_TAIL_RE = re.compile(r"\bn(\d{1,5}[a-z]{0,2})\b")
_ALNUM_TAIL_RE = re.compile(r"\b(\d[a-z]{2}|\d{2,4}[a-z]{1,2})\b")
_ORDINAL_OR_UNIT_RE = re.compile(
    r"^\d+(?:st|nd|rd|th|ft|kt|kts|nm|sm|mi|hz|khz|mhz|am|pm|z)$",
    re.IGNORECASE,
)

_SENTENCE_CAP_RE = re.compile(r"(^|[.!?]\s+)([a-z])")
_AIRPORT_CAP_RE = re.compile(r"\b([A-Z][A-Za-z\-']*)\s+airport\b")


def _format_vhf_digits(digits: str) -> str | None:
    if len(digits) == 4:
        val = int(digits)
        if 1180 <= val <= 1369:
            return f"{digits[:3]}.{digits[3:]}"
    elif len(digits) == 5:
        val = int(digits)
        if 11800 <= val <= 13697 and digits[-1] in ("0", "2", "5", "7"):
            return f"{digits[:3]}.{digits[3:]}"
    return None


def _format_altitude_digits(digits: str) -> str | None:
    val = int(digits)
    if 1000 <= val <= 45000 and val % 100 == 0:
        return f"{val:,}"
    return None


def _title_phrase(phrase: str) -> str:
    return " ".join(w[:1].upper() + w[1:] for w in phrase.split())


class AltimeterFormatPlugin(BasePostProcessor):
    """Insert decimal point into 4-digit altimeter settings (3029 -> 30.29)."""

    name = "altimeter_format"
    stage = Stage.DISPLAY
    order = 60
    modes = frozenset({"display"})

    def process(self, text: str, ctx: PostProcessContext) -> str:
        return _ALTIMETER_RE.sub(r"altimeter \1.\2", text)


class AltitudeFormatPlugin(BasePostProcessor):
    """Insert thousands comma into spoken/numeric altitudes (12000 -> 12,000)."""

    name = "altitude_format"
    stage = Stage.DISPLAY
    order = 62
    modes = frozenset({"display"})

    def process(self, text: str, ctx: PostProcessContext) -> str:
        def _rep_pre(m: re.Match[str]) -> str:
            fmt = _format_altitude_digits(m.group(2))
            return f"{m.group(1)}{fmt}" if fmt else m.group(0)

        def _rep_feet(m: re.Match[str]) -> str:
            fmt = _format_altitude_digits(m.group(1))
            return fmt if fmt else m.group(0)

        s = _ALTITUDE_PRE_RE.sub(_rep_pre, text)
        return _ALTITUDE_FEET_RE.sub(_rep_feet, s)


class FrequencyFormatPlugin(BasePostProcessor):
    """Insert decimal point into undotted VHF COM frequencies (13362 -> 133.62)."""

    name = "frequency_format"
    stage = Stage.DISPLAY
    order = 64
    modes = frozenset({"display"})

    def process(self, text: str, ctx: PostProcessContext) -> str:
        def _rep_cue(m: re.Match[str]) -> str:
            fmt = _format_vhf_digits(m.group(3))
            return f"{m.group(1)}{m.group(2)}{fmt}" if fmt else m.group(0)

        def _rep_lead(m: re.Match[str]) -> str:
            fmt = _format_vhf_digits(m.group(2))
            return f"{m.group(1)}{fmt}" if fmt else m.group(0)

        s = _FREQ_CUE_RE.sub(_rep_cue, text)
        return _FREQ_LEAD_RE.sub(_rep_lead, s)


class DisplayCasePlugin(BasePostProcessor):
    """Apply cockpit-readable casing (sentences, acronyms, NATO, tails, airports)."""

    name = "display_case"
    stage = Stage.DISPLAY
    order = 68
    modes = frozenset({"display"})

    def process(self, text: str, ctx: PostProcessContext) -> str:
        s = _ACRONYM_RE.sub(lambda m: m.group(1).upper(), text)
        s = _PRONOUN_I_RE.sub("I", s)
        s = _XRAY_HYPHEN_RE.sub("X-ray", s)
        s = _PROPER_WORD_RE.sub(lambda m: m.group(1).capitalize(), s)
        s = _RUNWAY_WORD_RE.sub("Runway", s)
        s = _RUNWAY_SUFFIX_RE.sub(lambda m: m.group(1) + m.group(2).upper(), s)

        # Tail numbers: N-numbers and digit+letter suffixes (skip ordinals/units).
        s = _N_TAIL_RE.sub(lambda m: "N" + m.group(1).upper(), s)
        s = _ALNUM_TAIL_RE.sub(
            lambda m: m.group(0) if _ORDINAL_OR_UNIT_RE.match(m.group(0)) else m.group(0).upper(),
            s,
        )

        # Exact ownship callsign casing when configured.
        if ctx.callsign:
            cs = " ".join(ctx.callsign.split()).strip()
            if cs:
                repl_cs = cs.upper() if re.fullmatch(r"[A-Za-z0-9-]+", cs) else cs
                pat = re.compile(rf"(?<!\w){re.escape(cs)}(?!\w)", re.IGNORECASE)
                s = pat.sub(repl_cs, s)

        # Active and nearby airport names from context.
        airport_names = [a for a in (ctx.active_airport, *ctx.nearby_airports) if a]
        for raw_name in sorted(set(airport_names), key=len, reverse=True):
            cleaned = " ".join(raw_name.split()).strip()
            if len(cleaned) < 3:
                continue
            pat = re.compile(rf"(?<!\w){re.escape(cleaned)}(?!\w)", re.IGNORECASE)
            s = pat.sub(_title_phrase(cleaned), s)

        s = _AIRPORT_CAP_RE.sub(lambda m: f"{m.group(1)} Airport", s)
        s = _SENTENCE_CAP_RE.sub(lambda m: m.group(1) + m.group(2).upper(), s)
        return s


PLUGINS = (
    AltimeterFormatPlugin(),
    AltitudeFormatPlugin(),
    FrequencyFormatPlugin(),
    DisplayCasePlugin(),
)
