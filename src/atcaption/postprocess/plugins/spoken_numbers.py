"""Spoken-number normalization plugin for ATC transcripts (pure stdlib)."""

from __future__ import annotations

import re

from ..base import BasePostProcessor, PostProcessContext, Stage

_DIGIT_WORDS = {
    "zero": "0", "oh": "0", "one": "1", "two": "2", "three": "3",
    "four": "4", "five": "5", "six": "6", "seven": "7",
    "eight": "8", "nine": "9", "niner": "9",
}
_NONZERO_DIGIT_WORDS = {k: v for k, v in _DIGIT_WORDS.items() if v != "0"}
_TENS = {
    "twenty": 20, "thirty": 30, "forty": 40, "fifty": 50,
    "sixty": 60, "seventy": 70, "eighty": 80, "ninety": 90,
}
_TEENS = {
    "ten": 10, "eleven": 11, "twelve": 12, "thirteen": 13, "fourteen": 14,
    "fifteen": 15, "sixteen": 16, "seventeen": 17, "eighteen": 18, "nineteen": 19,
}
_SCALES = {"hundred": 100, "thousand": 1_000, "million": 1_000_000}

# Maximal runs of number words ("two one three", "one two thousand",
# "three thousand five hundred", "one one eight point five").
_NUMBER_WORDS = sorted(
    set(_DIGIT_WORDS) | set(_TENS) | set(_TEENS) | set(_SCALES) | {"point"},
    key=len,
    reverse=True,
)
NON_POINT_NUMBER_WORDS = tuple(w for w in _NUMBER_WORDS if w != "point")

_NW_ALT = "|".join(_NUMBER_WORDS)
_NUMBER_RUN_RE = re.compile(rf"\b(?:{_NW_ALT})(?:\s+(?:{_NW_ALT}))*\b")

# "twenty-one" style compounds must be space-normalized before run parsing.
_TENS_WORDS = sorted(_TENS, key=len, reverse=True)
_HYPHENATED_TENS_UNITS_RE = re.compile(
    r"\b(" + "|".join(_TENS_WORDS) + r")-(" + "|".join(_NONZERO_DIGIT_WORDS) + r")\b"
)

# English prose idioms where standalone "one" should not become "1".
_PROSE_ONE_PREV = frozenset({
    "last", "this", "that", "another", "next", "first", "only",
    "which", "every", "each", "some", "any", "no",
})
_PROSE_ONE_NEXT = frozenset({
    "more", "time", "day", "thing", "second", "minute", "moment",
    "way", "side", "of",
})
_PREV_WORD_RE = re.compile(r"([a-z]+)\s*$")
_NEXT_WORD_RE = re.compile(r"^\s+([a-z]+)\b")


def parse_number_run(tokens: list[str]) -> list[str]:
    """Parse one maximal run of number words into output tokens.

    Handles standard ATC spoken-number shapes:
      - digit-by-digit: "two one three" -> ["213"], "five" -> ["5"]
      - scale-bound:    "one two thousand" -> ["12000"],
                        "three thousand five hundred" -> ["3500"],
                        "five hundred thousand" -> ["500000"]
      - tens-units:     "twenty five" -> ["25"], "twenty five hundred" -> ["2500"]
      - decimals:       "one one eight point five" -> ["118.5"]
    """
    if "point" in tokens:
        idx = tokens.index("point")
        left, right = tokens[:idx], tokens[idx + 1:]
        if left and right and all(t in _DIGIT_WORDS for t in right):
            left_out = parse_number_run(left)
            if len(left_out) == 1 and left_out[0].isdigit():
                frac = "".join(_DIGIT_WORDS[t] for t in right)
                return [f"{left_out[0]}.{frac}"]
        return list(tokens)

    chunks: list[dict] = []
    i, n = 0, len(tokens)
    while i < n:
        tok = tokens[i]
        if tok in _DIGIT_WORDS:
            buf = ""
            while i < n and tokens[i] in _DIGIT_WORDS:
                buf += _DIGIT_WORDS[tokens[i]]
                i += 1
            chunks.append({"value": buf, "scale": None})
        elif tok in _TENS:
            val = _TENS[tok]
            if i + 1 < n and tokens[i + 1] in _NONZERO_DIGIT_WORDS:
                val += int(_NONZERO_DIGIT_WORDS[tokens[i + 1]])
                i += 1
            chunks.append({"value": val, "scale": None})
            i += 1
        elif tok in _TEENS:
            chunks.append({"value": _TEENS[tok], "scale": None})
            i += 1
        elif tok in _SCALES:
            if not chunks:
                return list(tokens)
            chunks[-1]["scale"] = (chunks[-1]["scale"] or 1) * _SCALES[tok]
            i += 1
        else:
            return list(tokens)

    out: list[str] = []
    total = 0
    has_scaled = False
    for ch in chunks:
        if ch["scale"] is not None:
            total += int(str(ch["value"])) * ch["scale"]
            has_scaled = True
        elif has_scaled:
            total += int(str(ch["value"]))
        else:
            out.append(str(ch["value"]))
    if has_scaled:
        out.append(str(total))
    return out if out else list(tokens)


def _is_prose_one(text: str, start: int, end: int) -> bool:
    prev_m = _PREV_WORD_RE.search(text[:start])
    if prev_m and prev_m.group(1) in _PROSE_ONE_PREV:
        return True
    next_m = _NEXT_WORD_RE.match(text[end:])
    if next_m and next_m.group(1) in _PROSE_ONE_NEXT:
        return True
    return False


class SpokenNumbersPlugin(BasePostProcessor):
    """Convert spoken ATC number runs to digits while guarding prose 'one'."""

    name = "spoken_numbers"
    stage = Stage.NUMBERS
    order = 30
    modes = frozenset({"eval", "display"})

    def process(self, text: str, ctx: PostProcessContext) -> str:
        s = _HYPHENATED_TENS_UNITS_RE.sub(lambda m: f"{m.group(1)} {m.group(2)}", text)

        def _replace_run(match: re.Match[str]) -> str:
            tokens = match.group(0).split()
            if tokens == ["one"] and _is_prose_one(s, match.start(), match.end()):
                return "one"
            return " ".join(parse_number_run(tokens))

        return _NUMBER_RUN_RE.sub(_replace_run, s)


PLUGINS = (SpokenNumbersPlugin(),)
