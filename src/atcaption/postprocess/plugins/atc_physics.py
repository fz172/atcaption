"""ATC physics and grammar guards (`Stage.DISPLAY`, pure stdlib).

Handles three universal aviation formatting/physics rules before decimal/casing
plugins run:
* 2-digit compass headings zero-padded to 3 digits (``heading 60`` -> ``heading 060``)
* Mode-A octal transponder squawks (3-digit leading zero pad; clipped 5-digit trim;
  non-octal 4-digit codes containing ``8``/``9`` left unguessed)
* Clipped 5-digit barometric altimeter cleanup (``30299`` / ``33029`` -> ``3029``)
"""

from __future__ import annotations

import re

from ..base import BasePostProcessor, PostProcessContext, Stage

__all__ = ["AtcPhysicsGrammarPlugin", "PLUGINS"]

_HEADING_2D_RE = re.compile(
    r"\b(heading)\s+(0[1-9]|[1-9]\d)\b(?!\s*(?:degrees?\s+(?:left|right)|%|percent|knots|miles|feet)\b)",
    re.IGNORECASE,
)

_SQUAWK_3D_RE = re.compile(
    r"\b(squawk)\s+([0-7]{3})\b(?!\s*(?:feet|miles|knots)\b)",
    re.IGNORECASE,
)
_SQUAWK_5D_RE = re.compile(r"\b(squawk)\s+(\d{5})\b", re.IGNORECASE)
_OCTAL_DIGITS = frozenset("01234567")
_STANDARD_SQUAWKS = frozenset({"1200", "1202", "7500", "7600", "7700"})

_ALTIMETER_5D_RE = re.compile(r"\b(altimeter)\s+(\d{5})\b", re.IGNORECASE)
_VALID_ALTIMETER_PREF = frozenset({"28", "29", "30", "31"})


class AtcPhysicsGrammarPlugin(BasePostProcessor):
    """Apply ATC heading zero-padding, Mode-A squawk octal, and altimeter cleanup."""

    name = "atc_physics_grammar"
    stage = Stage.DISPLAY
    order = 59
    modes = frozenset({"display"})

    def process(self, text: str, ctx: PostProcessContext) -> str:
        cur = _HEADING_2D_RE.sub(lambda m: f"{m.group(1)} 0{m.group(2)}", text)
        cur = _SQUAWK_3D_RE.sub(lambda m: f"{m.group(1)} 0{m.group(2)}", cur)

        def _repl_squawk5(m: re.Match[str]) -> str:
            cue, d = m.group(1), m.group(2)
            if d[0] in "89" and set(d[1:]) <= _OCTAL_DIGITS:
                return f"{cue} {d[1:]}"
            if d[4] in "89" and set(d[:4]) <= _OCTAL_DIGITS:
                return f"{cue} {d[:4]}"
            if d[:4] in _STANDARD_SQUAWKS and d[4] == d[3]:
                return f"{cue} {d[:4]}"
            if d[1:] in _STANDARD_SQUAWKS and d[0] == d[1]:
                return f"{cue} {d[1:]}"
            return m.group(0)

        cur = _SQUAWK_5D_RE.sub(_repl_squawk5, cur)

        def _repl_alt5(m: re.Match[str]) -> str:
            cue, d = m.group(1), m.group(2)
            if d[:2] in _VALID_ALTIMETER_PREF and d[3] == d[4]:
                return f"{cue} {d[:4]}"
            if d[:2] not in _VALID_ALTIMETER_PREF and d[1:3] in _VALID_ALTIMETER_PREF:
                return f"{cue} {d[1:]}"
            return m.group(0)

        return _ALTIMETER_5D_RE.sub(_repl_alt5, cur)


PLUGINS = (AtcPhysicsGrammarPlugin(),)
