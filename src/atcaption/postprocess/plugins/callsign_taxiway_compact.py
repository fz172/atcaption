"""Compact US callsigns and taxiway designators for cockpit display (`Stage.DISPLAY`)."""

from __future__ import annotations

import re

from ..base import BasePostProcessor, PostProcessContext, Stage

__all__ = ["CallsignTaxiwayCompactPlugin", "PLUGINS", "expand_compact_display"]

_NATO_BY_LETTER: dict[str, str] = {
    "A": "Alpha", "B": "Bravo", "C": "Charlie", "D": "Delta", "E": "Echo",
    "F": "Foxtrot", "G": "Golf", "H": "Hotel", "I": "India", "J": "Juliett",
    "K": "Kilo", "L": "Lima", "M": "Mike", "N": "November", "O": "Oscar",
    "P": "Papa", "Q": "Quebec", "R": "Romeo", "S": "Sierra", "T": "Tango",
    "U": "Uniform", "V": "Victor", "W": "Whiskey", "X": "X-ray", "Y": "Yankee",
    "Z": "Zulu",
}

_NATO_TO_LETTER: dict[str, str] = {
    "alpha": "A", "alfa": "A", "bravo": "B", "charlie": "C", "delta": "D",
    "echo": "E", "foxtrot": "F", "golf": "G", "hotel": "H", "india": "I",
    "juliet": "J", "juliett": "J", "kilo": "K", "lima": "L", "mike": "M",
    "november": "N", "oscar": "O", "papa": "P", "quebec": "Q", "romeo": "R",
    "sierra": "S", "tango": "T", "uniform": "U", "victor": "V",
    "whiskey": "W", "whisky": "W", "xray": "X", "x-ray": "X",
    "yankee": "Y", "zulu": "Z",
}

_NATO_PAT = "|".join(sorted((re.escape(k) for k in _NATO_TO_LETTER), key=len, reverse=True))
_ATIS_PREV_RE = re.compile(r"\b(?:information|atis|with|have|got)\s*$", re.IGNORECASE)
_NON_CALLSIGN_PREV_RE = re.compile(
    r"\b(?:runway|heading|squawk|altimeter|maintain|climb|descend|"
    r"passing|leaving|below|above|flight\s+level|at|miles|feet)\s*$",
    re.IGNORECASE,
)
_WEATHER_NEXT_RE = re.compile(r"^\s*,?\s*(?:weather|time)\b", re.IGNORECASE)
_TIME_WEATHER_UNIT_RE = re.compile(
    r"^\s+(?:feet|miles|knots|celsius|fahrenheit|percent|o'clock|zulu|thousand|hundred|weather|time)\b",
    re.IGNORECASE,
)

# C1: "November 6539 Hotel" / "November 23, Mike Zulu" -> "N6539H" / "N23MZ"
_CALLSIGN_NOV_FULL_RE = re.compile(
    rf"\bNovember\s*,?\s*(\d{{1,4}})\s*,?\s*({_NATO_PAT})(?:\s*,?\s*({_NATO_PAT}))?\b",
    re.IGNORECASE,
)
# C2: "November 61696" -> "N61696"
_CALLSIGN_NOV_DIGITS_RE = re.compile(
    rf"\bNovember\s*,?\s*(\d{{3,5}})\b(?!\s*,?\s*(?:{_NATO_PAT}|feet|miles|knots|degrees|runway|zulu)\b)",
    re.IGNORECASE,
)
# C3: "6539 Hotel" / "532 Sierra Lima" / "2 Alpha Lima" / "4 Hotel Papa" -> "6539H" / "532SL" / "2AL" / "4HP"
_CALLSIGN_ABBREV_RE = re.compile(
    rf"\b(\d{{1,4}})\s*,?\s*({_NATO_PAT})(?:\s*,?\s*({_NATO_PAT}))?\b",
    re.IGNORECASE,
)
# Idempotency helper for compacted "00z" (skipped by DisplayCasePlugin's z-unit guard)
_COMPACT_00Z_RE = re.compile(r"\b00z\b")

# T1: "<NATO> <1..2 digits>" -> "Y1", "Y2", "D2"
_TAXIWAY_ALNUM_RE = re.compile(rf"\b({_NATO_PAT})\s+(\d{{1,2}})\b", re.IGNORECASE)
_DELTA_CUE_PREV_RE = re.compile(
    r"\b(?:taxiway|via|on|cross(?:ing)?|hold\s+short(?:\s+of)?|short\s+of|"
    r"exit(?:\s+(?:on|at))?|turn\s+(?:left|right)\s+(?:on|at))\s*$",
    re.IGNORECASE,
)
# T2: Taxiway cue followed by 1+ taxiway items (<NATO> | [A-Za-z]\d{1,2} | [A-Za-z])
_TW_ITEM_PAT = rf"(?:{_NATO_PAT}|[A-Za-z]\d{{1,2}}|[A-Za-z])\b"
_TW_SEP_PAT = r"(?:\s*,\s*|\s+(?:and|to|then)\s+|\s+)"
_TAXIWAY_CUE_STR = (
    r"(?:taxiway|via|hold\s+short(?:\s+of)?|short\s+of|cross(?:ing)?|"
    r"exit(?:\s+(?:on|at))?|turn\s+(?:left|right)\s+(?:on|at)|"
    r"taxi(?:\s+to)?(?:\s+(?:parking|ramp|fbo|hangar|runway\s+\d{1,2}[LRC]?))?|"
    r"(?:left|right)\s+on|on)"
)
_TAXIWAY_CHAIN_RE = re.compile(
    rf"\b({_TAXIWAY_CUE_STR})\b(\s+{_TW_ITEM_PAT}(?:{_TW_SEP_PAT}{_TW_ITEM_PAT})*)",
    re.IGNORECASE,
)
_TW_CHAIN_ITEM_RE = re.compile(rf"\b({_TW_ITEM_PAT})\b", re.IGNORECASE)
_STRICT_ALPHA_CUE_RE = re.compile(
    r"(?:taxiway|via|hold\s+short(?:\s+of)?|short\s+of|cross(?:ing)?)\s*$",
    re.IGNORECASE,
)

# T3: Adjacent NATO word or single letter next to already-compacted "[A-Z]\d{1,2}"
_LOWER_TW_ALNUM_RE = re.compile(r"\b([a-z]\d{1,2})\b")
_TW_LEFT_NATO_RE = re.compile(
    rf"\b({_NATO_PAT})\b((?:\s*,\s*|\s+)[A-Z]\d{{1,2}}\b)",
    re.IGNORECASE,
)
_TW_RIGHT_NATO_RE = re.compile(
    rf"(\b[A-Z]\d{{1,2}}(?:\s*,\s*|\s+))({_NATO_PAT})\b",
    re.IGNORECASE,
)
_TW_LEFT_LOWER_RE = re.compile(r"\b([b-hj-z])\b((?:\s*,\s*|\s+)[A-Z]\d{1,2}\b)")
_TW_RIGHT_LOWER_RE = re.compile(r"(\b[A-Z]\d{1,2}(?:\s*,\s*|\s+))([b-hj-z])\b")

# Expansion helpers (inverse of cockpit display compaction for WER scoring)
_MASK_RUNWAY_RE = re.compile(r"\bRunway\s+\d{1,2}[LRC]\b", re.IGNORECASE)
_EXP_NOV_RE = re.compile(r"\bN([1-9]\d{0,4})([A-HJ-NP-Z]{0,2})\b")
_EXP_ABBREV_RE = re.compile(r"\b(\d{1,4})([A-HJ-NP-Z]{1,2})\b")
_EXP_UPPER_UNIT_SKIP = frozenset({"KT", "FT", "NM", "SM", "MI", "HZ", "AM", "PM"})
_EXP_TW_CHAIN_RE = re.compile(
    rf"\b((?i:{_TAXIWAY_CUE_STR}))\b(\s+(?:[A-Z]\d{{1,2}}|[A-Z])\b(?:{_TW_SEP_PAT}(?:[A-Z]\d{{1,2}}|[A-Z])\b)*)"
)
_EXP_TW_UPPER_ITEM_RE = re.compile(r"\b([A-Z]\d{1,2}|[A-Z])\b")
_EXP_TW_UPPER_ALNUM_RE = re.compile(r"\b([A-Z])(\d{1,2})\b")
_EXP_TW_LEFT_UPPER_RE = re.compile(r"\b([A-Z])\b((?:\s*,\s*|\s+)[A-Z]\d{1,2}\b)")
_EXP_TW_RIGHT_UPPER_RE = re.compile(r"(\b[A-Z]\d{1,2}(?:\s*,\s*|\s+))([A-Z])\b")


def expand_compact_display(text: str) -> str:
    """Expand compacted N-numbers and taxiway letters back to NATO words for WER scoring."""
    if not text:
        return text

    masked: list[str] = []

    def _mask_rwy(m: re.Match[str]) -> str:
        idx = len(masked)
        masked.append(m.group(0))
        return f"\x00RWY{idx}\x00"

    cur = _MASK_RUNWAY_RE.sub(_mask_rwy, text)

    def _repl_exp_nov(m: re.Match[str]) -> str:
        digits, letters = m.group(1), m.group(2)
        if len(digits) + len(letters) < 3:
            return m.group(0)
        parts = ["November", digits]
        parts.extend(_NATO_BY_LETTER[ch] for ch in letters)
        return " ".join(parts)

    cur = _EXP_NOV_RE.sub(_repl_exp_nov, cur)

    def _repl_exp_abbrev(m: re.Match[str]) -> str:
        digits, letters = m.group(1), m.group(2)
        if len(digits) + len(letters) < 3 or letters in _EXP_UPPER_UNIT_SKIP:
            return m.group(0)
        nato_words = " ".join(_NATO_BY_LETTER[ch] for ch in letters)
        return f"{digits} {nato_words}"

    cur = _EXP_ABBREV_RE.sub(_repl_exp_abbrev, cur)

    def _repl_exp_tw_chain(m: re.Match[str]) -> str:
        cue, body = m.group(1), m.group(2)

        def _exp_item(im: re.Match[str]) -> str:
            tok = im.group(1)
            if len(tok) == 1 and tok in _NATO_BY_LETTER:
                return _NATO_BY_LETTER[tok]
            return f"{_NATO_BY_LETTER[tok[0]]} {tok[1:]}"

        return f"{cue}{_EXP_TW_UPPER_ITEM_RE.sub(_exp_item, body)}"

    cur = _EXP_TW_CHAIN_RE.sub(_repl_exp_tw_chain, cur)
    cur = _EXP_TW_LEFT_UPPER_RE.sub(lambda m: f"{_NATO_BY_LETTER[m.group(1)]}{m.group(2)}", cur)
    cur = _EXP_TW_RIGHT_UPPER_RE.sub(lambda m: f"{m.group(1)}{_NATO_BY_LETTER[m.group(2)]}", cur)
    cur = _EXP_TW_UPPER_ALNUM_RE.sub(lambda m: f"{_NATO_BY_LETTER[m.group(1)]} {m.group(2)}", cur)

    for idx, orig in enumerate(masked):
        cur = cur.replace(f"\x00RWY{idx}\x00", orig)
    return cur


def _valid_n_letters(letters: str) -> bool:
    return bool(letters) and "I" not in letters and "O" not in letters


def _is_zulu_clock(digits: str, letters: str) -> bool:
    return (
        len(digits) == 4
        and letters == "Z"
        and int(digits[:2]) <= 23
        and int(digits[2:]) <= 59
    )


class CallsignTaxiwayCompactPlugin(BasePostProcessor):
    """Compact spoken N-numbers (`Cessna 6539H`, `N6539H`) and taxiways (`via C`, `Y1`)."""

    name = "callsign_taxiway_compact"
    stage = Stage.DISPLAY
    order = 70
    modes = frozenset({"display"})

    def process(self, text: str, ctx: PostProcessContext) -> str:
        cur = text

        # C1: November <digits> <NATO1>[ <NATO2>] -> N<digits><letters>
        def _repl_c1(m: re.Match[str]) -> str:
            if _ATIS_PREV_RE.search(cur[: m.start()]):
                return m.group(0)
            digits = m.group(1)
            if digits.startswith("0"):
                return m.group(0)
            l1 = _NATO_TO_LETTER[m.group(2).lower()]
            l2 = _NATO_TO_LETTER[m.group(3).lower()] if m.group(3) else ""
            letters = l1 + l2
            if len(digits) + len(letters) > 5 or not _valid_n_letters(letters):
                return m.group(0)
            return f"N{digits}{letters}"

        cur = _CALLSIGN_NOV_FULL_RE.sub(_repl_c1, cur)

        # C2: November <3..5 digits> -> N<digits>
        def _repl_c2(m: re.Match[str]) -> str:
            if _ATIS_PREV_RE.search(cur[: m.start()]):
                return m.group(0)
            digits = m.group(1)
            if digits.startswith("0"):
                return m.group(0)
            return f"N{digits}"

        cur = _CALLSIGN_NOV_DIGITS_RE.sub(_repl_c2, cur)

        # C3: Abbreviated / prefixed <digits> <NATO1>[ <NATO2>] -> <digits><letters>
        def _repl_c3(m: re.Match[str]) -> str:
            digits = m.group(1)
            l1 = _NATO_TO_LETTER[m.group(2).lower()]
            l2 = _NATO_TO_LETTER[m.group(3).lower()] if m.group(3) else ""
            letters = l1 + l2
            total_len = len(digits) + len(letters)
            if not (3 <= total_len <= 5) or not _valid_n_letters(letters):
                return m.group(0)
            if _is_zulu_clock(digits, letters) or _WEATHER_NEXT_RE.match(cur[m.end() :]):
                return m.group(0)
            if _NON_CALLSIGN_PREV_RE.search(cur[: m.start()]):
                return m.group(0)
            return f"{digits}{letters}"

        cur = _CALLSIGN_ABBREV_RE.sub(_repl_c3, cur)
        cur = _COMPACT_00Z_RE.sub("00Z", cur)

        # T1: <NATO> <1..2 digits> -> <L><digits>
        def _repl_t1(m: re.Match[str]) -> str:
            word = m.group(1).lower()
            digits = m.group(2)
            if word == "november" or _ATIS_PREV_RE.search(cur[: m.start()]):
                return m.group(0)
            if _TIME_WEATHER_UNIT_RE.match(cur[m.end() :]):
                return m.group(0)
            if word == "delta" and not _DELTA_CUE_PREV_RE.search(cur[: m.start()]):
                return m.group(0)
            return f"{_NATO_TO_LETTER[word]}{digits}"

        cur = _TAXIWAY_ALNUM_RE.sub(_repl_t1, cur)

        # T1 idempotency: lowercase y1 / d2 after DisplayCasePlugin on pass 2 -> Y1 / D2
        cur = _LOWER_TW_ALNUM_RE.sub(lambda m: m.group(1).upper(), cur)

        # T2: Cue-anchored taxiway chains ("via Charlie cross 33", "on Bravo.", "via Alpha, Bravo and Charlie")
        def _repl_t2(m: re.Match[str]) -> str:
            if _ATIS_PREV_RE.search(cur[: m.start()]):
                return m.group(0)
            cue = m.group(1)
            body = m.group(2)

            def _repl_item(im: re.Match[str]) -> str:
                tok = im.group(1)
                low = tok.lower()
                if low in _NATO_TO_LETTER:
                    if _WEATHER_NEXT_RE.match(body[im.end() :]) or _WEATHER_NEXT_RE.match(cur[m.end() :]):
                        return tok
                    return _NATO_TO_LETTER[low]
                if len(tok) >= 2 and tok[0].isalpha() and tok[1:].isdigit():
                    return tok.upper()
                if len(tok) == 1 and tok.isalpha():
                    # Re-uppercase single-letter taxiway on pass 2 while guarding English "a"
                    # (e.g., "on a downwind" stays lowercase "a"; "via a" / "via A, b" -> "A").
                    if low == "a":
                        preceding = (cue + body[: im.start()]).rstrip()
                        trailing = body[im.end() :]
                        if _STRICT_ALPHA_CUE_RE.search(preceding) or trailing.lstrip().startswith((",", "and ")):
                            return "A"
                        return tok
                    return tok.upper()
                return tok

            return f"{cue}{_TW_CHAIN_ITEM_RE.sub(_repl_item, body)}"

        cur = _TAXIWAY_CHAIN_RE.sub(_repl_t2, cur)

        # T3: Adjacent NATO word / single letter next to compacted "[A-Z]\d{1,2}"
        def _repl_t3_left_nato(m: re.Match[str]) -> str:
            if _ATIS_PREV_RE.search(cur[: m.start()]):
                return m.group(0)
            return f"{_NATO_TO_LETTER[m.group(1).lower()]}{m.group(2)}"

        def _repl_t3_right_nato(m: re.Match[str]) -> str:
            if _WEATHER_NEXT_RE.match(cur[m.end() :]):
                return m.group(0)
            return f"{m.group(1)}{_NATO_TO_LETTER[m.group(2).lower()]}"

        cur = _TW_LEFT_NATO_RE.sub(_repl_t3_left_nato, cur)
        cur = _TW_RIGHT_NATO_RE.sub(_repl_t3_right_nato, cur)
        cur = _TW_LEFT_LOWER_RE.sub(
            lambda m: m.group(0) if _ATIS_PREV_RE.search(cur[: m.start()]) else f"{m.group(1).upper()}{m.group(2)}",
            cur,
        )
        cur = _TW_RIGHT_LOWER_RE.sub(lambda m: f"{m.group(1)}{m.group(2).upper()}", cur)

        return cur


PLUGINS = (CallsignTaxiwayCompactPlugin(),)
