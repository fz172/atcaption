"""Location-aware VHF frequency validation & shorthand cleanup (`Stage.CONTEXT`)."""

from __future__ import annotations

import re

from ..base import BasePostProcessor, PostProcessContext, Stage

__all__ = ["FrequencyValidatorPlugin", "PLUGINS"]

_NATO_PAT = (
    "alpha|alfa|bravo|charlie|delta|echo|foxtrot|golf|hotel|india|"
    "juliet|juliett|kilo|lima|mike|november|oscar|papa|quebec|romeo|"
    "sierra|tango|uniform|victor|whiskey|whisky|x-ray|xray|yankee|zulu"
)

_FREQ_VALIDATOR_RE = re.compile(
    r"\b(contact|monitor|switch(?:\s+to)?|over\s+to|tower|ground|approach|"
    r"departure|atis|awos|ctaf|frequency)(\s+(?:on|is))?\s+"
    r"(\d{2,3}\.\d{1,3}|\d{3,6}|\d{2,3}\s+\d{1,3})\b"
    rf"(?!\s+(?:{_NATO_PAT}|feet|miles|knots|degrees)\b)",
    re.IGNORECASE,
)


def _char_edit_dist(a: str, b: str) -> int:
    dp = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        prev = dp[0]
        dp[0] = i
        for j, cb in enumerate(b, 1):
            cur = dp[j]
            dp[j] = prev if ca == cb else 1 + min(prev, dp[j], dp[j - 1])
            prev = cur
    return dp[-1]


class FrequencyValidatorPlugin(BasePostProcessor):
    """Snap 1-digit-off or shorthand VHF frequencies to active published ones."""

    name = "frequency_validator"
    stage = Stage.CONTEXT
    order = 59
    modes = frozenset({"display"})

    def process(self, text: str, ctx: PostProcessContext) -> str:
        if not ctx.active_frequencies:
            return text

        pub_pairs: list[tuple[str, str]] = []
        seen: set[str] = set()
        for raw_f in ctx.active_frequencies:
            cleaned = raw_f.strip()
            if not cleaned or cleaned in seen:
                continue
            seen.add(cleaned)
            pub_pairs.append((cleaned, cleaned.replace(".", "")))
        if not pub_pairs:
            return text

        def _repl(m: re.Match[str]) -> str:
            cue = m.group(1)
            mid = m.group(2) or ""
            raw_tok = m.group(3)
            tok_nodot = re.sub(r"[.\s]+", "", raw_tok)

            # Exact published match (including space-separated/undotted forms like "118 6" -> "118.6")
            exact = [f for f, nodot in pub_pairs if nodot == tok_nodot]
            if exact:
                return f"{cue}{mid} {exact[0]}"

            # Shorthand missing leading "1" (e.g. "18.6", "18 6", "186" -> "118.6")
            is_shorthand_shape = ("." in raw_tok or " " in raw_tok or len(tok_nodot) == 3)
            if is_shorthand_shape and len(tok_nodot) in (3, 4):
                shorthand = "1" + tok_nodot
                sh_matches = [f for f, nodot in pub_pairs if nodot == shorthand]
                if len(sh_matches) == 1:
                    return f"{cue}{mid} {sh_matches[0]}"

            # Dotted or 4-6 digit VHF-range token with unique edit-distance-1 published frequency
            if "." not in raw_tok and not (
                len(tok_nodot) in (4, 5, 6) and tok_nodot[:2] in ("11", "12", "13")
            ):
                return m.group(0)
            cands = [
                f for f, nodot in pub_pairs
                if abs(len(nodot) - len(tok_nodot)) <= 1 and _char_edit_dist(nodot, tok_nodot) == 1
            ]
            if len(cands) == 1:
                return f"{cue}{mid} {cands[0]}"
            return m.group(0)

        return _FREQ_VALIDATOR_RE.sub(_repl, text)


PLUGINS = (FrequencyValidatorPlugin(),)
