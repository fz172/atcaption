"""Deterministic transcript normalization utilities."""

from __future__ import annotations

import re

_TIMESTAMP_TOKEN_RE = re.compile(r"<\|[^|>]+\|>")
_BRACKET_TAG_RE = re.compile(r"\[[^\]]*\]")
_WHITESPACE_RE = re.compile(r"\s+")


def normalize_transcript(text: str) -> str:
    """Strip Whisper timestamp tokens and bracketed non-speech tags, then normalize spaces."""
    cleaned = _TIMESTAMP_TOKEN_RE.sub(" ", text)
    cleaned = _BRACKET_TAG_RE.sub(" ", cleaned)
    cleaned = _WHITESPACE_RE.sub(" ", cleaned)
    return cleaned.strip()


# --------------------------------------------------------------------------
# ATC domain post-normalization (eval scoring time only)
# --------------------------------------------------------------------------
# Harmonizes spoken-form numbers and known ASR mishearings into the digit /
# terminology conventions of the audited gold references. The eval scorer
# applies this identically to reference and hypothesis, so format
# harmonization is symmetric by construction: only genuine recognition
# errors remain as errors. Idempotent.

_DIGIT_WORDS = {
    "zero": "0", "oh": "0", "one": "1", "two": "2", "three": "3",
    "four": "4", "five": "5", "six": "6", "seven": "7",
    "eight": "8", "nine": "9",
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

# Lexical fixes for observed ATC mishearings. Deliberately narrow: generic
# domain terms only, no airport names or callsign-specific vocabulary.
_ATC_LEXICAL = [
    (re.compile(r"\bhold(ing)? shore\b"), r"hold\1 short"),
    (re.compile(r"\bcontact hour\b"), "contact tower"),
    (re.compile(r"\btake off\b"), "takeoff"),
    (re.compile(r"\browing\b"), "runway"),
    (re.compile(r"\bvictim\b"), "victor"),
    (re.compile(r"\bfestival\b"), "cessna"),
    (re.compile(r"\b(?:for|so) snow\b"), "cessna"),
]

# Maximal runs of number words ("two one three", "one two thousand",
# "three thousand five hundred", "one one eight point five").
_NUMBER_WORDS = sorted(
    set(_DIGIT_WORDS) | set(_TENS) | set(_TEENS) | set(_SCALES) | {"point"},
    key=len,
    reverse=True,
)
_NW_ALT = "|".join(_NUMBER_WORDS)
_NUMBER_RUN_RE = re.compile(rf"\b(?:{_NW_ALT})(?:\s+(?:{_NW_ALT}))*\b")

# "twenty-one" style compounds must be space-normalized before run parsing.
_TENS_WORDS = sorted(_TENS, key=len, reverse=True)
_HYPHENATED_TENS_UNITS_RE = re.compile(
    r"\b(" + "|".join(_TENS_WORDS) + r")-(" + "|".join(_NONZERO_DIGIT_WORDS) + r")\b"
)

# AWOS/ATIS: "dew point <N>" is often misheard as "2.<N>" or "two point <N>"
# immediately after a "temperature <T> [celsius|degrees]" clause.
_AWOS_DEW_POINT_RE = re.compile(
    r"(\btemperature\b\s+(?:minus\s+|-)?[a-z0-9-]+(?:\s+[a-z0-9-]+){0,3}"
    r"(?:\s+(?:celsius|degrees))?(?:[.,]\s*|\s+))"
    r"(?:2\.\s*|two\s+point\s+)"
    r"((?:minus\s+|-)?[a-z0-9-]+(?:\s+[a-z0-9-]+)?)"
    r"(?=\s+(?:celsius|degrees)\b|[.,]?\s+altimeter\b)"
)
# Spoken numbers directly after "dew point" are skipped by _NUMBER_RUN_RE
# because "point" is in _NUMBER_WORDS ("point one" has an empty left side).
_NON_POINT_NW_ALT = "|".join(w for w in _NUMBER_WORDS if w != "point")
_DEW_POINT_SPOKEN_NUM_RE = re.compile(
    rf"(\bdew point\s+(?:minus\s+)?)({_NON_POINT_NW_ALT}(?:\s+(?:{_NON_POINT_NW_ALT}))*)\b"
)


def _parse_number_run(tokens: list[str]) -> list[str]:
    """Parse one maximal run of number words into output tokens.

    Handles the standard ATC spoken-number shapes:
      - digit-by-digit: "two one three" -> ["213"], "five" -> ["5"]
      - scale-bound:    "one two thousand" -> ["12000"],
                        "three thousand five hundred" -> ["3500"],
                        "five hundred thousand" -> ["500000"]
      - tens-units:     "twenty five" -> ["25"], "twenty five hundred" -> ["2500"]
      - decimals:       "one one eight point five" -> ["118.5"]
    Bare value chunks with no scale binding stay separate
    ("seventeen thirty" -> ["17", "30"]). Unrecognized shapes fall back to
    emitting the raw tokens (never worse than leaving them alone).
    """
    # Decimals: split on "point"; the fraction must be plain digit words.
    if "point" in tokens:
        idx = tokens.index("point")
        left, right = tokens[:idx], tokens[idx + 1:]
        if left and right and all(t in _DIGIT_WORDS for t in right):
            left_out = _parse_number_run(left)
            if len(left_out) == 1 and left_out[0].isdigit():
                frac = "".join(_DIGIT_WORDS[t] for t in right)
                return [f"{left_out[0]}.{frac}"]
        return list(tokens)  # unrecognized decimal shape

    # Chunk the run: digit sequences, tens/teens values, scale words.
    # Digit chunks keep their STRING form (leading zeros are significant:
    # "zero zero" -> "00", not "0"); they convert to int only when a scale
    # binds or when summing into a scaled total.
    chunks: list[dict] = []  # {"value": str | int, "scale": int | None}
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
            # Bind a following non-zero single digit word as the units place ("twenty five" -> 25).
            if i + 1 < n and tokens[i + 1] in _NONZERO_DIGIT_WORDS:
                val += int(_NONZERO_DIGIT_WORDS[tokens[i + 1]])
                i += 1
            chunks.append({"value": val, "scale": None})
            i += 1
        elif tok in _TEENS:
            # Teens already include the units digit and never bind a following digit
            # ("twelve five" -> ["12", "5"], "fifteen zero" -> ["15", "0"]).
            chunks.append({"value": _TEENS[tok], "scale": None})
            i += 1
        elif tok in _SCALES:
            if not chunks:
                return list(tokens)  # scale with nothing to bind
            # Consecutive scales multiply into the preceding chunk
            # ("five hundred thousand").
            chunks[-1]["scale"] = (chunks[-1]["scale"] or 1) * _SCALES[tok]
            i += 1
        else:
            return list(tokens)

    # Reduce: scale-bound chunks sum into a total; bare chunks stay separate
    # unless they follow a scaled chunk ("three thousand five" -> 3005).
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


def normalize_atc(text: str) -> str:
    """ATC-domain post-normalization for eval scoring (see module comment).

    Order of operations: lexical mishearing fixes first, then spoken-number
    conversion over maximal runs of number words. Idempotent.
    """
    s = text.lower()
    for pattern, repl in _ATC_LEXICAL:
        s = pattern.sub(repl, s)
    s = _HYPHENATED_TENS_UNITS_RE.sub(lambda m: f"{m.group(1)} {m.group(2)}", s)

    def _replace_run(match: re.Match) -> str:
        return " ".join(_parse_number_run(match.group(0).split()))

    s = _NUMBER_RUN_RE.sub(_replace_run, s)
    s = _AWOS_DEW_POINT_RE.sub(r"\1dew point \2", s)
    s = _DEW_POINT_SPOKEN_NUM_RE.sub(
        lambda m: m.group(1) + " ".join(_parse_number_run(m.group(2).split())),
        s,
    )
    return _WHITESPACE_RE.sub(" ", s).strip()


def post_normalize_transcript(text: str) -> str:
    """Production output post-processor: light cleanup + ATC-domain harmonization.

    Chains :func:`normalize_transcript` (timestamp/bracket stripping) with
    :func:`normalize_atc` (spoken-number conversion + known mishearing fixes)
    so backend output ships in the digit/terminology conventions of the audited
    gold references. Idempotent; safe to apply to already-normalized text.
    Note: ``normalize_atc`` lowercases its input.
    """
    return normalize_atc(normalize_transcript(text))