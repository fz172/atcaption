"""AWOS/ATIS 'dew point' mishearing repair plugin (pure stdlib)."""

from __future__ import annotations

import re

from ..base import BasePostProcessor, PostProcessContext, Stage
from .spoken_numbers import NON_POINT_NUMBER_WORDS, parse_number_run

# AWOS/ATIS: "dew point <N>" is often misheard as "2.<N>" or "two point <N>"
# immediately after a "temperature <T> [celsius|degrees]" clause.
_AWOS_DEW_POINT_RE = re.compile(
    r"(\btemperature\b\s+(?:minus\s+|-)?[a-z0-9-]+(?:\s+[a-z0-9-]+){0,3}"
    r"(?:\s+(?:celsius|degrees))?(?:[.,]\s*|\s+))"
    r"(?:2\.\s*|two\s+point\s+)"
    r"((?:minus\s+|-)?[a-z0-9-]+(?:\s+[a-z0-9-]+)?)"
    r"(?=\s+(?:celsius|degrees)\b|[.,]?\s+altimeter\b)"
)

# Mid-AWOS utterance-initial clip (no preceding "temperature" clause), e.g.
# "2.7 celsius altimeter 3018 inches of mercury."
_MID_AWOS_DEW_POINT_RE = re.compile(
    r"^(\s*)(?:2\.\s*|two\s+point\s+)"
    r"((?:minus\s+|-)?[a-z0-9-]+(?:\s+[a-z0-9-]+)?)"
    r"(?=\s+(?:celsius|degrees)\b[,.]?\s+altimeter\b)"
)

# Spoken numbers directly after "dew point" are skipped by _NUMBER_RUN_RE
# because "point" is in _NUMBER_WORDS ("point one" has an empty left side).
_NON_POINT_NW_ALT = "|".join(NON_POINT_NUMBER_WORDS)
_DEW_POINT_SPOKEN_NUM_RE = re.compile(
    rf"(\bdew point\s+(?:minus\s+)?)({_NON_POINT_NW_ALT}(?:\s+(?:{_NON_POINT_NW_ALT}))*)\b"
)


class AwosDewPointPlugin(BasePostProcessor):
    """Repair AWOS/ATIS 'dew point <N>' misheard as '2.<N>' / 'two point <N>'."""

    name = "awos_dewpoint"
    stage = Stage.DOMAIN
    order = 40
    modes = frozenset({"eval", "display"})

    def process(self, text: str, ctx: PostProcessContext) -> str:
        s = _AWOS_DEW_POINT_RE.sub(r"\1dew point \2", text)
        s = _MID_AWOS_DEW_POINT_RE.sub(r"\1dew point \2", s)
        return _DEW_POINT_SPOKEN_NUM_RE.sub(
            lambda m: m.group(1) + " ".join(parse_number_run(m.group(2).split())),
            s,
        )


PLUGINS = (AwosDewPointPlugin(),)
