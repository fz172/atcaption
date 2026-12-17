"""Airport taxiway context validation plugin (`Stage.CONTEXT`, pure stdlib)."""

from __future__ import annotations

import re

from ..base import BasePostProcessor, PostProcessContext, Stage

__all__ = ["TaxiwayValidatorPlugin", "PLUGINS"]

_NATO_BY_LETTER: dict[str, str] = {
    "A": "Alpha",
    "B": "Bravo",
    "C": "Charlie",
    "D": "Delta",
    "E": "Echo",
    "F": "Foxtrot",
    "G": "Golf",
    "H": "Hotel",
    "I": "India",
    "J": "Juliett",
    "K": "Kilo",
    "L": "Lima",
    "M": "Mike",
    "N": "November",
    "O": "Oscar",
    "P": "Papa",
    "Q": "Quebec",
    "R": "Romeo",
    "S": "Sierra",
    "T": "Tango",
    "U": "Uniform",
    "V": "Victor",
    "W": "Whiskey",
    "X": "X-ray",
    "Y": "Yankee",
    "Z": "Zulu",
}

_NATO_TO_LETTER: dict[str, str] = {
    "alpha": "A",
    "alfa": "A",
    "bravo": "B",
    "charlie": "C",
    "delta": "D",
    "echo": "E",
    "foxtrot": "F",
    "golf": "G",
    "hotel": "H",
    "india": "I",
    "juliet": "J",
    "juliett": "J",
    "kilo": "K",
    "lima": "L",
    "mike": "M",
    "november": "N",
    "oscar": "O",
    "papa": "P",
    "quebec": "Q",
    "romeo": "R",
    "sierra": "S",
    "tango": "T",
    "uniform": "U",
    "victor": "V",
    "whiskey": "W",
    "whisky": "W",
    "xray": "X",
    "x-ray": "X",
    "yankee": "Y",
    "zulu": "Z",
}

_NATO_VHF_NEIGHBORS: dict[str, frozenset[str]] = {
    "X": frozenset({"Y", "S"}),
    "Y": frozenset({"X", "J", "W"}),
    "J": frozenset({"Y", "G"}),
    "B": frozenset({"V", "P", "D"}),
    "C": frozenset({"Z", "S"}),
    "D": frozenset({"T", "B"}),
    "E": frozenset({"K"}),
    "F": frozenset({"S"}),
    "G": frozenset({"J"}),
    "K": frozenset({"Q", "E"}),
    "L": frozenset({"N", "M"}),
    "M": frozenset({"N"}),
    "N": frozenset({"M", "L"}),
    "P": frozenset({"B", "T"}),
    "Q": frozenset({"K"}),
    "S": frozenset({"F", "C", "Z", "X"}),
    "T": frozenset({"D", "P"}),
    "V": frozenset({"B"}),
    "W": frozenset({"Y"}),
    "Z": frozenset({"C", "S"}),
}

_NATO_PAT = "|".join(sorted((re.escape(k) for k in _NATO_TO_LETTER), key=len, reverse=True))
_TW_ALNUM_SPOKEN_RE = re.compile(rf"\b({_NATO_PAT})\s+(\d{{1,2}})\b", re.IGNORECASE)
_TW_DESIGNATOR_ALNUM_RE = re.compile(r"^([A-Z])(\d{1,2})$")

_ATIS_PREV_RE = re.compile(r"\b(?:information|atis|with|have|got)\s*$", re.IGNORECASE)
_NON_TW_PREV_RE = re.compile(
    r"\b(?:runway|heading|squawk|altimeter|maintain|climb|descend|"
    r"flight\s+level|miles|feet)\s*$",
    re.IGNORECASE,
)
_UNIT_NEXT_RE = re.compile(
    r"^\s+(?:feet|miles|knots|zulu|o'clock|celsius|fahrenheit|thousand|hundred|weather|time)\b",
    re.IGNORECASE,
)
_TAXIWAY_PRE_CUE_RE = re.compile(
    r"\b(?:taxiway|via|hold\s+short(?:\s+of)?|short\s+of|cross(?:ing)?|"
    r"exit(?:\s+(?:on|at))?|turn\s+(?:left|right)(?:\s+(?:on|at))?|"
    r"(?:left|right)\s+on|on|taxi(?:\s+to(?:\s+(?:parking|(?:the\s+)?ramp|fbo))?)?|"
    r"to\s+(?:parking|(?:the\s+)?ramp))\b",
    re.IGNORECASE,
)
_TAXIWAY_POST_CUE_RE = re.compile(
    r"\b(?:monitor\s+ground|contact\s+ground|over\s+to\s+ground|"
    r"to\s+(?:parking|(?:the\s+)?ramp)|contact\s+tower|hold\s+short)\b",
    re.IGNORECASE,
)
_ADJ_LEFT_NATO_RE = re.compile(rf"\b({_NATO_PAT})\s*,?\s*$", re.IGNORECASE)
_ADJ_RIGHT_NATO_RE = re.compile(rf"^\s*,?\s*({_NATO_PAT})\b", re.IGNORECASE)


def _sentence_before(text: str, pos: int, max_chars: int = 48) -> str:
    chunk = text[max(0, pos - max_chars) : pos]
    for sep in (".", "?", "!"):
        idx = chunk.rfind(sep)
        if idx != -1:
            chunk = chunk[idx + 1 :]
    return chunk


def _sentence_after(text: str, pos: int, max_chars: int = 32) -> str:
    chunk = text[pos : pos + max_chars]
    for sep in (".", "?", "!"):
        idx = chunk.find(sep)
        if idx != -1:
            chunk = chunk[:idx]
    return chunk


class TaxiwayValidatorPlugin(BasePostProcessor):
    """Snap impossible alphanumeric taxiways (`X-ray 2`, `Juliett 2`) using airport layout."""

    name = "taxiway_validator"
    stage = Stage.CONTEXT
    order = 57
    modes = frozenset({"display"})

    def process(self, text: str, ctx: PostProcessContext) -> str:
        if not text or not ctx.active_taxiways:
            return text

        # Airport-scope guard: if the utterance names a different nearby airport,
        # do not validate taxiways against ctx.active_airport's layout.
        if ctx.nearby_airports:
            active_norm = (ctx.active_airport or "").strip().lower()
            for ap in ctx.nearby_airports:
                ap_norm = ap.strip().lower()
                if not ap_norm or ap_norm == active_norm:
                    continue
                if re.search(rf"\b{re.escape(ap_norm)}\b", text, re.IGNORECASE):
                    return text

        valid_set = {t.strip().upper() for t in ctx.active_taxiways if t and t.strip()}
        if not valid_set:
            return text

        by_digits: dict[str, list[str]] = {}
        for twy in ctx.active_taxiways:
            t_norm = twy.strip().upper()
            m_twy = _TW_DESIGNATOR_ALNUM_RE.match(t_norm)
            if m_twy:
                by_digits.setdefault(m_twy.group(2), []).append(t_norm)

        if not by_digits:
            return text

        def _has_adj_valid_letter(start: int, end: int) -> bool:
            m_left = _ADJ_LEFT_NATO_RE.search(text[:start])
            if m_left:
                left_word = m_left.group(1).lower()
                left_letter = _NATO_TO_LETTER[left_word]
                if left_word != "november" and left_letter in valid_set:
                    return True
            m_right = _ADJ_RIGHT_NATO_RE.match(text[end:])
            if m_right:
                right_word = m_right.group(1).lower()
                right_letter = _NATO_TO_LETTER[right_word]
                if right_word != "november" and right_letter in valid_set:
                    return True
            return False

        def _repl(m: re.Match[str]) -> str:
            word = m.group(1).lower()
            digits = m.group(2)
            if word == "november":
                return m.group(0)
            start, end = m.start(), m.end()
            before = text[:start]
            after = text[end:]
            if _ATIS_PREV_RE.search(before) or _NON_TW_PREV_RE.search(before) or _UNIT_NEXT_RE.match(after):
                return m.group(0)

            letter = _NATO_TO_LETTER[word]
            obs = f"{letter}{digits}"
            if obs in valid_set:
                return m.group(0)

            cands = by_digits.get(digits)
            if not cands:
                return m.group(0)

            sent_before = _sentence_before(text, start)
            has_pre_cue = bool(_TAXIWAY_PRE_CUE_RE.search(sent_before))
            if word == "delta" and not has_pre_cue:
                return m.group(0)

            sent_after = _sentence_after(text, end)
            has_post_cue = bool(_TAXIWAY_POST_CUE_RE.search(sent_after))
            if not (has_pre_cue or has_post_cue or _has_adj_valid_letter(start, end)):
                return m.group(0)

            if len(cands) == 1:
                chosen = cands[0]
            else:
                neighbors = _NATO_VHF_NEIGHBORS.get(letter, frozenset())
                phonetic_cands = [c for c in cands if c[0] in neighbors]
                if len(phonetic_cands) != 1:
                    return m.group(0)
                chosen = phonetic_cands[0]

            return f"{_NATO_BY_LETTER[chosen[0]]} {digits}"

        return _TW_ALNUM_SPOKEN_RE.sub(_repl, text)


PLUGINS = (TaxiwayValidatorPlugin(),)
