"""Contextual ATC phrase & preposition homophone cleanup (`Stage.CONTEXT`, pure stdlib)."""

from __future__ import annotations

import re

from ..base import BasePostProcessor, PostProcessContext, Stage
from .location_context import _normalize_runway_bases

__all__ = ["AtcPhraseCleanupPlugin", "PLUGINS"]

_NATO_PAT = (
    "alpha|alfa|bravo|charlie|delta|echo|foxtrot|golf|hotel|india|"
    "juliet|juliett|kilo|lima|mike|november|oscar|papa|quebec|romeo|"
    "sierra|tango|uniform|victor|whiskey|whisky|x-ray|xray|yankee|zulu"
)

_PREP_4_RE = re.compile(
    r"\b(downwind|base|final|crosswind|upwind|cleared|clear|inbound|outbound|"
    r"taxi|departing|turning|entering|maneuvering|left|right)\s+4\s+"
    r"(runway|left|right|north|south|east|west|takeoff|landing|the option|full stop|high speed)\b",
    re.IGNORECASE,
)
_GLUED_RWY4_RE = re.compile(
    r"\b(entering|departing|runway|base|final|downwind|crosswind|upwind)\s+"
    r"(\d{1,2})4\s+(high|takeoff|landing|departure|full|the|left|right)\b",
    re.IGNORECASE,
)
_ENTER_45_RE = re.compile(
    r"\b(enter(?:ing)?)\s+[23]45(?=,|\s+(?:for|left|right|downwind|traffic)\b)",
    re.IGNORECASE,
)
_PREP_2_ACTION_RE = re.compile(
    r"\b(cleared|clear)\s+2\s+(land|takeoff|enter|cross|depart)\b",
    re.IGNORECASE,
)
_PREP_2_FACILITY_RE = re.compile(
    r"\b(over)\s+2\s+(ground|tower|approach|departure|center|unicom|ctaf)\b",
    re.IGNORECASE,
)
_TEST_CALLSIGN_RE = re.compile(
    rf"\btest\s+(\d)\s+({_NATO_PAT})\s+({_NATO_PAT})\b",
    re.IGNORECASE,
)


class AtcPhraseCleanupPlugin(BasePostProcessor):
    """Fix preposition/digit homophones, pattern-entry 45s, and 'Test -> Cessna'."""

    name = "atc_phrase_cleanup"
    stage = Stage.CONTEXT
    order = 52
    modes = frozenset({"display"})

    def process(self, text: str, ctx: PostProcessContext) -> str:
        cur = _PREP_4_RE.sub(r"\1 for \2", text)
        bases = set(_normalize_runway_bases(ctx.active_runways))
        if bases:
            def _repl_rwy4(m: re.Match[str]) -> str:
                if m.group(2).lstrip("0") in bases or m.group(2) in bases:
                    return f"{m.group(1)} {m.group(2)} for {m.group(3)}"
                return m.group(0)

            cur = _GLUED_RWY4_RE.sub(_repl_rwy4, cur)
        cur = _ENTER_45_RE.sub(r"\1 the 45", cur)
        cur = _PREP_2_ACTION_RE.sub(r"\1 to \2", cur)
        cur = _PREP_2_FACILITY_RE.sub(r"\1 to \2", cur)
        return _TEST_CALLSIGN_RE.sub(r"cessna \1 \2 \3", cur)


PLUGINS = (AtcPhraseCleanupPlugin(),)
