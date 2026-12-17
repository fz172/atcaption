"""ADS-B / ownship callsign cleanup plugin (`Stage.CONTEXT`, pure stdlib)."""

from __future__ import annotations

import re

from ..base import BasePostProcessor, PostProcessContext, Stage

__all__ = [
    "AdsbCallsignCleanupPlugin",
    "PLUGINS",
    "extract_high_confidence_n_tails",
    "nato_similarity",
    "parse_airline_callsign",
    "parse_faa_n_tail",
]

# US / common ICAO 3-letter airline codes -> (canonical spoken telephony, *aliases)
_ICAO_AIRLINE_TELEPHONY: dict[str, tuple[str, ...]] = {
    "SWA": ("Southwest",),
    "UAL": ("United",),
    "AAL": ("American",),
    "DAL": ("Delta",),
    "ASA": ("Alaska",),
    "JBU": ("JetBlue", "Jet Blue"),
    "SKW": ("SkyWest", "Sky West"),
    "ENY": ("Envoy",),
    "RPA": ("Brickyard", "Republic"),
    "JIA": ("Blue Streak", "PSA"),
    "NKS": ("Spirit Wings", "Spirit"),
    "FFT": ("Frontier Flight", "Frontier"),
    "AAY": ("Allegiant",),
    "QXE": ("Horizon",),
    "EDV": ("Endeavor",),
    "ASH": ("Air Shuttle", "Mesa"),
    "SCX": ("Sun Country",),
    "HAL": ("Hawaiian",),
    "FDX": ("FedEx", "Fed Ex"),
    "UPS": ("UPS",),
    "EJA": ("ExecJet", "NetJets"),
    "LXJ": ("Flexjet",),
    "BAW": ("Speedbird",),
    "ACA": ("Air Canada",),
    "DLH": ("Lufthansa",),
    "AFR": ("Air France",),
    "WJA": ("WestJet",),
    "AMX": ("Aeromexico",),
    "VOI": ("Volaris",),
}

_AIRLINE_CALLSIGN_RE = re.compile(r"^([A-Z]{3})([1-9][0-9]{0,3})$")

_NATO_BY_LETTER: dict[str, str] = {
    "A": "alpha",
    "B": "bravo",
    "C": "charlie",
    "D": "delta",
    "E": "echo",
    "F": "foxtrot",
    "G": "golf",
    "H": "hotel",
    "I": "india",
    "J": "juliett",
    "K": "kilo",
    "L": "lima",
    "M": "mike",
    "N": "november",
    "O": "oscar",
    "P": "papa",
    "Q": "quebec",
    "R": "romeo",
    "S": "sierra",
    "T": "tango",
    "U": "uniform",
    "V": "victor",
    "W": "whiskey",
    "X": "x-ray",
    "Y": "yankee",
    "Z": "zulu",
}

_NATO_WORD_TO_LETTER: dict[str, str] = {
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

# FAA 14 CFR § 47.15: N + 1..5 digits (first digit 1-9) + 0..2 letters (no I/O), total <= 5 chars.
_FAA_N_TAIL_RE = re.compile(r"^N([1-9][0-9]{0,4})([A-HJ-NP-Z]{0,2})$")

# Hard stopword veto: real ATC / English words must never be treated as garbled NATO words.
_ATC_STOPWORDS: frozenset[str] = frozenset({
    "left", "right", "downwind", "base", "final", "upwind", "crosswind",
    "inbound", "outbound", "north", "south", "east", "west", "clear",
    "cleared", "climb", "descend", "turn", "turning", "hold", "short",
    "land", "landing", "departing", "taxi", "contact", "monitor", "roger",
    "wilco", "check", "traffic", "tower", "ground", "runway", "wind",
    "feet", "miles", "with", "for", "from", "over", "into", "at", "on",
    "in", "to", "the", "and", "or", "full", "stop", "pattern", "midfield",
    "area", "entering", "enter", "exit", "exiting", "crossing", "cross",
    "number", "heading", "altitude", "altimeter", "squawk", "information",
    "atis", "awos", "visual", "approach", "departure", "report",
    "reporting", "advise", "advised", "thank", "thanks", "you", "please",
    "good", "morning", "afternoon", "evening", "day", "last", "call",
    "line", "long", "local", "is", "are", "was", "be", "will", "we",
    "i", "a", "an",
})

_CURATED_NATO_ALIASES: dict[str, str] = {
    "alfa": "alpha",
    "juliet": "juliett",
    "xray": "x-ray",
    "x-ray": "x-ray",
    "sarah": "sierra",
    "seara": "sierra",
    "ecko": "echo",
    "ego": "echo",
    "leva": "lima",
    "lema": "lima",
    "max": "mike",
    "mic": "mike",
    "whisky": "whiskey",
}

_PREFIX_CUES: tuple[str, ...] = (
    "november", "cessna", "skyhawk", "cherokee", "piper", "cirrus",
    "bonanza", "mooney", "experimental", "sling", "citabria", "beech",
    "beechcraft", "diamond", "grumman", "warrior", "archer", "helicopter",
    "tbm", "rv", "lancair", "stationair", "skylane", "traffic",
)

_ATIS_PREV_WORDS: frozenset[str] = frozenset({"information", "with", "have", "got", "atis"})

_GARBLED_DIGIT_MAP: dict[str, tuple[str, ...]] = {
    "ine": ("9",),
    "niner": ("9",),
    "line": ("1", "9"),
    "won": ("1",),
    "one": ("1",),
    "to": ("2",),
    "too": ("2",),
    "two": ("2",),
    "tree": ("3",),
    "three": ("3",),
    "for": ("4",),
    "four": ("4",),
    "fife": ("5",),
    "five": ("5",),
    "ate": ("8",),
    "eight": ("8",),
    "oh": ("0",),
}

_HOMOPHONE_SINGLE_DIGIT: dict[str, str] = {
    "to": "2",
    "too": "2",
    "two": "2",
    "for": "4",
    "four": "4",
    "won": "1",
    "one": "1",
    "ate": "8",
    "eight": "8",
    "tree": "3",
    "three": "3",
}

_VHF_CONSONANT_GROUPS: tuple[frozenset[str], ...] = (
    frozenset({"p", "b"}),
    frozenset({"t", "d"}),
    frozenset({"k", "g"}),
    frozenset({"f", "v"}),
    frozenset({"s", "z"}),
    frozenset({"m", "n"}),
)
_CLOSE_LABIAL_LIQUID_PAIRS: frozenset[frozenset[str]] = frozenset({
    frozenset({"v", "m"}),
    frozenset({"v", "b"}),
    frozenset({"l", "r"}),
    frozenset({"c", "s"}),
})
_VOWELS = frozenset({"a", "e", "i", "o", "u", "y"})

_NATO_PAT = "|".join(sorted((re.escape(k) for k in _NATO_WORD_TO_LETTER), key=len, reverse=True))
_PREFIX_PAT = "|".join(sorted(_PREFIX_CUES, key=len, reverse=True))
_GARBLED_DIGIT_PAT = "|".join(sorted(_GARBLED_DIGIT_MAP, key=len, reverse=True))
_LEAD_GARBLED_DIGIT_MAP: dict[str, tuple[str, ...]] = {
    **_GARBLED_DIGIT_MAP,
    "fly": ("5",),
}
_LEAD_GARBLED_PAT = "|".join(sorted(_LEAD_GARBLED_DIGIT_MAP, key=len, reverse=True))
_SINGLE_DIGIT_PAT = r"(?:[0-9]|" + "|".join(sorted(_HOMOPHONE_SINGLE_DIGIT, key=len, reverse=True)) + r")"

_NON_ALPHA_RE = re.compile(r"[^a-z]")
_PREV_WORD_RE = re.compile(r"([a-z]+)$", re.IGNORECASE)
_STRONG_PREFIX_SET = frozenset(_PREFIX_CUES)
_R4A_RE = re.compile(rf"\b(\d+)\s*,?\s*({_NATO_PAT})(?:\s+({_NATO_PAT}))?\b", re.IGNORECASE)
_R4B_RE = re.compile(r"\b(november)\s+(\d{6,})\b", re.IGNORECASE)
_R3_LEAD_RE = re.compile(
    rf"\b({_LEAD_GARBLED_PAT})\s+(\d{{1,3}})\s*,?\s*({_NATO_PAT})(?:\s+({_NATO_PAT}))?\b",
    re.IGNORECASE,
)
_R3_RE = re.compile(
    rf"\b(\d{{1,4}})\s+({_GARBLED_DIGIT_PAT})\s+({_NATO_PAT})(?:\s+({_NATO_PAT}))?\b",
    re.IGNORECASE,
)
_R2A_RE = re.compile(
    rf"(?:\b({_PREFIX_PAT})\s+)?\b(\d{{1,5}})\s*,?\s*({_NATO_PAT})\s+([a-z-]+)\b",
    re.IGNORECASE,
)
_R2B_RE = re.compile(
    rf"(?:\b({_PREFIX_PAT})\s+)?\b({_SINGLE_DIGIT_PAT})\s+({_NATO_PAT})\s+([a-z-]+)\b",
    re.IGNORECASE,
)
_R6_CESSNA7_RE = re.compile(
    rf"\b7(\d)\s+({_NATO_PAT})\s+({_NATO_PAT})\b",
    re.IGNORECASE,
)
_R5_RE = re.compile(
    rf"(?:\b({_PREFIX_PAT})\s+)?\b(\d{{3,5}})\s*,?\s*({_NATO_PAT})(?:\s+({_NATO_PAT}))?\b",
    re.IGNORECASE,
)
_R5_PREFIX2D_RE = re.compile(
    rf"\b({_PREFIX_PAT})\s+(\d{{2}})\s*,?\s*({_NATO_PAT})\s+({_NATO_PAT})\b",
    re.IGNORECASE,
)
_R_SIERRA_ZERO_RE = re.compile(
    rf"\b(?:sierra\s+sierra|(?:0|zero)\s+sierra|sierra\s+(?:0|zero))\s+({_NATO_PAT})\b",
    re.IGNORECASE,
)
_R_DIGIT_SIERRA_ZERO_RE = re.compile(
    rf"\b([1-9]\d{{0,2}}0)\s*,?\s*sierra\s+({_NATO_PAT})\b",
    re.IGNORECASE,
)
_R1_RE = re.compile(
    rf"\b(\d{{1,5}})\s+({_NATO_PAT})(?:\s+({_NATO_PAT}))?\b",
    re.IGNORECASE,
)
_EXTRACT_PREFIX_FULL_RE = re.compile(
    rf"\b({_PREFIX_PAT})\s+(\d{{2,4}})\s+({_NATO_PAT})(?:\s+({_NATO_PAT}))?\b",
    re.IGNORECASE,
)
_EXTRACT_DIGIT_ONLY_RE = re.compile(
    rf"\b(november|cessna|skyhawk|cherokee|piper|cirrus|bonanza|mooney|experimental|sling)"
    rf"\s+(\d{{4,5}})\b(?!\s*(?:{_NATO_PAT})\b)",
    re.IGNORECASE,
)
_EXTRACT_BARE_3D_2L_RE = re.compile(
    rf"\b(\d{{3}})\s+({_NATO_PAT})\s+({_NATO_PAT})\b",
    re.IGNORECASE,
)
_EXTRACT_COMPACT_N_RE = re.compile(r"\b(N[1-9]\d{1,4}[A-HJ-NP-Z]{0,2})\b")
_EXTRACT_COMPACT_PREFIX_RE = re.compile(
    rf"\b(?:{_PREFIX_PAT})\s+([1-9]\d{{1,3}}[A-HJ-NP-Z]{{1,2}})\b",
    re.IGNORECASE,
)
_EXTRACT_COMPACT_BARE_RE = re.compile(r"\b([1-9]\d{2}[A-HJ-NP-Z]{2})\b")


def parse_airline_callsign(cs: str) -> tuple[str, str, str] | None:
    """Parse an ICAO airline flight callsign -> ``(callsign, icao, flight_num)``."""
    raw = cs.strip().upper()
    m = _AIRLINE_CALLSIGN_RE.match(raw)
    if not m:
        return None
    icao, num = m.group(1), m.group(2)
    if icao not in _ICAO_AIRLINE_TELEPHONY:
        return None
    return (raw, icao, num)


def parse_faa_n_tail(cs: str) -> tuple[str, str, str, str, str | None] | None:
    """Parse a valid FAA N-number -> ``(tail_cs, full_digits, letters, abbrev_d, two_d)``."""
    raw = cs.strip().upper()
    m = _FAA_N_TAIL_RE.match(raw)
    if not m:
        return None
    digits, letters = m.group(1), m.group(2)
    if len(digits) + len(letters) > 5:
        return None
    keep = max(1, 3 - len(letters))
    abbrev_d = digits[-keep:]
    two_d = digits[-2:] if (len(digits) >= 3 and len(letters) == 2) else None
    return (raw, digits, letters, abbrev_d, two_d)


def _phonetic_normalize(word: str) -> str:
    w = _NON_ALPHA_RE.sub("", word.lower())
    w = w.replace("ph", "f").replace("ck", "k").replace("qu", "kw").replace("q", "k").replace("x", "ks")
    out: list[str] = []
    for ch in w:
        if not out or out[-1] != ch:
            out.append(ch)
    return "".join(out)


def _sub_cost(a: str, b: str) -> float:
    if a == b:
        return 0.0
    if a in _VOWELS and b in _VOWELS:
        return 0.25
    for grp in _VHF_CONSONANT_GROUPS:
        if a in grp and b in grp:
            return 0.35
    if frozenset({a, b}) in _CLOSE_LABIAL_LIQUID_PAIRS:
        return 0.45
    return 1.0


def _onset_compatible(a: str, b: str) -> bool:
    if not a or not b:
        return False
    c1, c2 = a[0], b[0]
    if c1 == c2 or (c1 in _VOWELS and c2 in _VOWELS):
        return True
    for grp in _VHF_CONSONANT_GROUPS:
        if c1 in grp and c2 in grp:
            return True
    return frozenset({c1, c2}) in _CLOSE_LABIAL_LIQUID_PAIRS


def nato_similarity(token: str, expected_nato: str) -> float:
    """Return phonetic similarity in ``[0.0, 1.0]`` against ``expected_nato``."""
    tok_clean = token.lower().strip(".,!?;:\"'()")
    exp_clean = expected_nato.lower().strip()
    if not tok_clean or tok_clean in _ATC_STOPWORDS:
        return 0.0
    if tok_clean == exp_clean:
        return 1.0
    if _CURATED_NATO_ALIASES.get(tok_clean) == exp_clean:
        return 0.95

    na = _phonetic_normalize(tok_clean)
    nb = _phonetic_normalize(exp_clean)
    if not na or not nb:
        return 0.0
    if na == nb:
        return 0.98
    if not _onset_compatible(na, nb) or abs(len(na) - len(nb)) > 2:
        return 0.0

    m, n = len(na), len(nb)
    dp = [float(j) for j in range(n + 1)]
    for i in range(1, m + 1):
        prev = dp[0]
        dp[0] = float(i)
        ca = na[i - 1]
        for j in range(1, n + 1):
            cur = dp[j]
            sub = prev + _sub_cost(ca, nb[j - 1])
            dp[j] = min(sub, dp[j] + 1.0, dp[j - 1] + 1.0)
            prev = cur
    return max(0.0, 1.0 - (dp[n] / max(m, n)))


def _digit_edit_dist(a: str, b: str) -> int:
    dp = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        prev = dp[0]
        dp[0] = i
        for j, cb in enumerate(b, 1):
            cur = dp[j]
            dp[j] = prev if ca == cb else 1 + min(prev, dp[j], dp[j - 1])
            prev = cur
    return dp[-1]


def _preceded_by_atis_cue(text: str, start_idx: int) -> bool:
    before = text[:start_idx].rstrip(" ,.;:")
    m_prev = _PREV_WORD_RE.search(before)
    return bool(m_prev and m_prev.group(1).lower() in _ATIS_PREV_WORDS)


def _is_non_atis_november(text: str, start_idx: int, prefix_word: str | None) -> bool:
    if not prefix_word or prefix_word.lower() != "november":
        return False
    return not _preceded_by_atis_cue(text, start_idx)


def _has_valid_prefix(text: str, start_idx: int, prefix_word: str | None) -> bool:
    if not prefix_word:
        return False
    if prefix_word.lower() == "november":
        return _is_non_atis_november(text, start_idx, prefix_word)
    return True


def extract_high_confidence_n_tails(text: str) -> tuple[str, ...]:
    """Extract valid FAA US N-numbers mentioned cleanly in ``text``."""
    if not text:
        return ()
    found: list[str] = []
    seen: set[str] = set()

    def _add(cand: str) -> None:
        parsed = parse_faa_n_tail(cand)
        if parsed and parsed[0] not in seen:
            seen.add(parsed[0])
            found.append(parsed[0])

    for m in _EXTRACT_PREFIX_FULL_RE.finditer(text):
        pref, d = m.group(1), m.group(2)
        if not _has_valid_prefix(text, m.start(), pref):
            continue
        l1 = _NATO_WORD_TO_LETTER[m.group(3).lower()]
        l2 = _NATO_WORD_TO_LETTER[m.group(4).lower()] if m.group(4) else ""
        letters = l1 + l2
        if len(d) + len(letters) >= 4:
            _add(f"N{d}{letters}")

    for m in _EXTRACT_DIGIT_ONLY_RE.finditer(text):
        pref, d = m.group(1), m.group(2)
        if not _has_valid_prefix(text, m.start(), pref):
            continue
        _add(f"N{d}")

    for m in _EXTRACT_BARE_3D_2L_RE.finditer(text):
        d = m.group(1)
        letters = _NATO_WORD_TO_LETTER[m.group(2).lower()] + _NATO_WORD_TO_LETTER[m.group(3).lower()]
        _add(f"N{d}{letters}")

    for m in _EXTRACT_COMPACT_N_RE.finditer(text):
        cand = m.group(1)
        if len(cand) >= 4:
            _add(cand)

    for m in _EXTRACT_COMPACT_PREFIX_RE.finditer(text):
        cand = m.group(1).upper()
        if len(cand) >= 4 and not cand.endswith(("KT", "FT", "NM", "SM", "MI", "HZ", "AM", "PM")):
            _add(f"N{cand}")

    for m in _EXTRACT_COMPACT_BARE_RE.finditer(text):
        cand = m.group(1)
        if not cand.endswith(("KT", "FT", "NM", "SM", "MI", "HZ", "AM", "PM")):
            _add(f"N{cand}")

    return tuple(found)


class AdsbCallsignCleanupPlugin(BasePostProcessor):
    """Repair garbled aircraft callsigns using ownship & nearby ADS-B N-numbers."""

    name = "adsb_callsign_cleanup"
    stage = Stage.CONTEXT
    order = 58
    modes = frozenset({"display"})

    def process(self, text: str, ctx: PostProcessContext) -> str:
        raw_tails: list[str] = []
        if ctx.callsign:
            raw_tails.append(ctx.callsign)
        raw_tails.extend(ctx.nearby_callsigns)
        if not raw_tails:
            return text

        tails: list[tuple[str, str, str, str, str | None]] = []
        seen_tails: set[str] = set()
        airline_flights: dict[str, set[str]] = {}
        for cs in raw_tails:
            if not cs:
                continue
            parsed = parse_faa_n_tail(cs)
            if parsed and parsed[0] not in seen_tails:
                seen_tails.add(parsed[0])
                tails.append(parsed)
                continue
            parsed_air = parse_airline_callsign(cs)
            if parsed_air:
                _raw_cs, icao, flt_num = parsed_air
                airline_flights.setdefault(icao, set()).add(flt_num)
        if not tails and not airline_flights:
            return text

        def _matches_existing_tail(digits: str, letters: str) -> bool:
            for _cs, fd, lt, ab_d, two_d in tails:
                if lt != letters:
                    continue
                if digits == fd or digits == ab_d or (two_d is not None and digits == two_d):
                    return True
            return False

        def _apply_tail_rules(cur_text: str) -> str:
            cur = cur_text

            # R4a: Illegal N-number length (> 5 chars) followed by NATO letters.
            def _repl_r4a(m: re.Match[str]) -> str:
                digits = m.group(1)
                l1 = _NATO_WORD_TO_LETTER[m.group(2).lower()]
                l2 = _NATO_WORD_TO_LETTER[m.group(3).lower()] if m.group(3) else ""
                letters = l1 + l2
                if len(digits) + len(letters) <= 5:
                    return m.group(0)
                nato_str = " ".join(_NATO_BY_LETTER[c] for c in letters)
                end_matches = [
                    fd for _cs, fd, lt, _ab, _two in tails
                    if lt == letters and len(fd) >= 3 and digits.endswith(fd)
                ]
                if len(end_matches) == 1:
                    return f"{end_matches[0]} {nato_str}"
                start_matches = [
                    fd for _cs, fd, lt, _ab, _two in tails
                    if lt == letters and len(fd) >= 3 and digits.startswith(fd)
                ]
                if len(start_matches) == 1:
                    fd = start_matches[0]
                    rest = digits[len(fd):]
                    return f"{fd} {nato_str} {rest}" if rest else f"{fd} {nato_str}"
                return m.group(0)

            cur = _R4A_RE.sub(_repl_r4a, cur)

            # R4b: "November" followed by >= 6 digits (strictly illegal US tail).
            def _repl_r4b(m: re.Match[str]) -> str:
                if not _is_non_atis_november(cur, m.start(), m.group(1)):
                    return m.group(0)
                digits = m.group(2)
                pref_matches = [
                    fd for _cs, fd, lt, _ab, _two in tails
                    if lt == "" and 3 <= len(fd) <= 5 and digits.startswith(fd)
                ]
                if len(pref_matches) == 1:
                    fd = pref_matches[0]
                    return f"{m.group(1).lower()} {fd} {digits[len(fd):]}"
                suf_matches = [
                    fd for _cs, fd, lt, _ab, _two in tails
                    if lt == "" and 4 <= len(fd) <= 5 and digits.endswith(fd)
                ]
                if len(suf_matches) == 1:
                    return f"{m.group(1).lower()} {suf_matches[0]}"
                return m.group(0)

            cur = _R4B_RE.sub(_repl_r4b, cur)

            # R3_lead: Leading garbled digit word + digits + NATO letters ("fly 32 sierra lima" -> "532 sierra lima").
            def _repl_r3_lead(m: re.Match[str]) -> str:
                mapped_digits = _LEAD_GARBLED_DIGIT_MAP.get(m.group(1).lower(), ())
                d_rest = m.group(2)
                l1 = _NATO_WORD_TO_LETTER[m.group(3).lower()]
                l2 = _NATO_WORD_TO_LETTER[m.group(4).lower()] if m.group(4) else ""
                letters = l1 + l2
                cands = [
                    fd
                    for d_ins in mapped_digits
                    for _cs, fd, lt, _ab, _two in tails
                    if lt == letters and len(fd) >= 3 and fd == (d_ins + d_rest)
                ]
                if len(cands) == 1:
                    return f"{cands[0]} {' '.join(_NATO_BY_LETTER[c] for c in letters)}"
                return m.group(0)

            cur = _R3_LEAD_RE.sub(_repl_r3_lead, cur)

            # R3: Garbled digit token inside tail (e.g., "653 ine hotel" -> "6539 hotel").
            def _repl_r3(m: re.Match[str]) -> str:
                d_pref = m.group(1)
                mapped_digits = _GARBLED_DIGIT_MAP.get(m.group(2).lower(), ())
                if not mapped_digits:
                    return m.group(0)
                l1 = _NATO_WORD_TO_LETTER[m.group(3).lower()]
                l2 = _NATO_WORD_TO_LETTER[m.group(4).lower()] if m.group(4) else ""
                letters = l1 + l2
                cands = [
                    fd
                    for d_ins in mapped_digits
                    for _cs, fd, lt, _ab, _two in tails
                    if lt == letters and len(fd) >= 3 and fd == (d_pref + d_ins)
                ]
                if len(cands) == 1:
                    return f"{cands[0]} {' '.join(_NATO_BY_LETTER[c] for c in letters)}"
                return m.group(0)

            cur = _R3_RE.sub(_repl_r3, cur)

            # R2a: Garbled trailing NATO word after "<digits> <NATO1>".
            def _repl_r2a(m: re.Match[str]) -> str:
                pref = m.group(1)
                digits = m.group(2)
                l1 = _NATO_WORD_TO_LETTER[m.group(3).lower()]
                word = m.group(4).lower()
                if word in _NATO_WORD_TO_LETTER or word in _ATC_STOPWORDS:
                    return m.group(0)
                has_pref = _has_valid_prefix(cur, m.start(), pref)
                thresh = 0.60 if has_pref else 0.68

                cands: list[str] = []
                for _cs, fd, lt, ab_d, two_d in tails:
                    if len(lt) != 2 or lt[0] != l1:
                        continue
                    if has_pref and pref and pref.lower() == "november":
                        if digits != fd:
                            continue
                    elif digits not in (fd, ab_d) and (two_d is None or digits != two_d):
                        continue
                    cands.append(lt)
                if len(cands) != 1:
                    return m.group(0)
                exp_nato2 = _NATO_BY_LETTER[cands[0][1]]
                if nato_similarity(word, exp_nato2) < thresh:
                    return m.group(0)
                prefix_out = f"{pref.lower()} " if pref else ""
                return f"{prefix_out}{digits} {_NATO_BY_LETTER[l1]} {exp_nato2}"

            cur = _R2A_RE.sub(_repl_r2a, cur)

            # R2b: Single homophone + "<NATO1> <garbled NATO2>" (e.g., "to victor max" -> "2 victor mike").
            def _repl_r2b(m: re.Match[str]) -> str:
                pref = m.group(1)
                tok_d = m.group(2).lower()
                if tok_d.isdigit():
                    return m.group(0)
                digit = _HOMOPHONE_SINGLE_DIGIT.get(tok_d)
                if not digit:
                    return m.group(0)
                l1 = _NATO_WORD_TO_LETTER[m.group(3).lower()]
                word = m.group(4).lower()
                if word in _NATO_WORD_TO_LETTER or word in _ATC_STOPWORDS:
                    return m.group(0)
                has_pref = _has_valid_prefix(cur, m.start(), pref)
                thresh = 0.60 if has_pref else 0.68

                cands = [
                    lt for _cs, fd, lt, _ab, _two in tails
                    if len(lt) == 2 and lt[0] == l1 and fd.endswith(digit)
                ]
                if len(cands) != 1:
                    return m.group(0)
                exp_nato2 = _NATO_BY_LETTER[cands[0][1]]
                if nato_similarity(word, exp_nato2) < thresh:
                    return m.group(0)
                prefix_out = f"{pref.lower()} " if pref else ""
                return f"{prefix_out}{digit} {_NATO_BY_LETTER[l1]} {exp_nato2}"

            cur = _R2B_RE.sub(_repl_r2b, cur)

            # R6_cessna7: Spurious leading "7" (from misheard "Cessna") before "<d> <NATO1> <NATO2>".
            def _repl_r6_cessna7(m: re.Match[str]) -> str:
                d = m.group(1)
                l1 = _NATO_WORD_TO_LETTER[m.group(2).lower()]
                l2 = _NATO_WORD_TO_LETTER[m.group(3).lower()]
                letters = l1 + l2
                before = cur[: m.start()].rstrip(" ,.;:")
                prev_m = _PREV_WORD_RE.search(before)
                if prev_m and prev_m.group(1).lower() in _STRONG_PREFIX_SET:
                    return m.group(0)
                seven_d = f"7{d}"
                for _cs, fd, lt, ab_d, two_d in tails:
                    if lt == letters and (seven_d in (fd, ab_d) or two_d == seven_d):
                        return m.group(0)
                cands = [
                    fd for _cs, fd, lt, ab_d, _two in tails
                    if lt == letters and ab_d == d
                ]
                if len(cands) != 1:
                    return m.group(0)
                return f"cessna {d} {_NATO_BY_LETTER[l1]} {_NATO_BY_LETTER[l2]}"

            cur = _R6_CESSNA7_RE.sub(_repl_r6_cessna7, cur)

            # R5: Anchored 1-digit near-miss repair (digits length >= 3).
            def _repl_r5(m: re.Match[str]) -> str:
                pref = m.group(1)
                digits = m.group(2)
                l1 = _NATO_WORD_TO_LETTER[m.group(3).lower()]
                l2 = _NATO_WORD_TO_LETTER[m.group(4).lower()] if m.group(4) else ""
                letters = l1 + l2
                if _matches_existing_tail(digits, letters):
                    return m.group(0)
                has_pref = _has_valid_prefix(cur, m.start(), pref)
                if len(letters) == 1 and not has_pref:
                    return m.group(0)
                cands = [
                    fd for _cs, fd, lt, _ab, _two in tails
                    if lt == letters and len(fd) >= 3 and _digit_edit_dist(fd, digits) == 1
                ]
                if len(cands) != 1:
                    return m.group(0)
                prefix_out = f"{pref.lower()} " if pref else ""
                return f"{prefix_out}{cands[0]} {' '.join(_NATO_BY_LETTER[c] for c in letters)}"

            cur = _R5_RE.sub(_repl_r5, cur)

            # R5_prefix2d: Prefix-guarded 2-digit + 2-letter abbreviated tail repair
            # (e.g., "Cessna 22 Sierra Lima" -> "Cessna 32 Sierra Lima" for N532SL).
            def _repl_r5_prefix2d(m: re.Match[str]) -> str:
                pref = m.group(1)
                if not _has_valid_prefix(cur, m.start(), pref):
                    return m.group(0)
                digits = m.group(2)
                l1 = _NATO_WORD_TO_LETTER[m.group(3).lower()]
                l2 = _NATO_WORD_TO_LETTER[m.group(4).lower()]
                letters = l1 + l2
                if _matches_existing_tail(digits, letters):
                    return m.group(0)
                targets = [
                    two_d
                    for _cs, fd, lt, _ab, two_d in tails
                    if lt == letters
                    and len(fd) >= 3
                    and two_d is not None
                    and len(two_d) == 2
                    and _digit_edit_dist(two_d, digits) == 1
                ]
                unique_targets = list(dict.fromkeys(targets))
                if len(unique_targets) != 1:
                    return m.group(0)
                return f"{pref.lower()} {unique_targets[0]} {' '.join(_NATO_BY_LETTER[c] for c in letters)}"

            cur = _R5_PREFIX2D_RE.sub(_repl_r5_prefix2d, cur)

            # R_sierra_zero: VHF "Zero Zero" <-> "Sierra Sierra" confusion when a
            # unique active ADS-B/session tail ends in "00<L>" (P4.14 item 9).
            tails_00l: dict[str, list[str]] = {}
            for _cs, fd, lt, _ab, _two_d in tails:
                if len(lt) == 1 and fd.endswith("00"):
                    tails_00l.setdefault(lt, []).append(_cs)

            def _repl_sierra_zero(m: re.Match[str]) -> str:
                if _preceded_by_atis_cue(cur, m.start()):
                    return m.group(0)
                letter = _NATO_WORD_TO_LETTER[m.group(1).lower()]
                if len(tails_00l.get(letter, ())) != 1:
                    return m.group(0)
                return f"00 {_NATO_BY_LETTER[letter]}"

            cur = _R_SIERRA_ZERO_RE.sub(_repl_sierra_zero, cur)

            def _repl_digit_sierra_zero(m: re.Match[str]) -> str:
                digits = m.group(1)
                letter = _NATO_WORD_TO_LETTER[m.group(2).lower()]
                if _matches_existing_tail(digits, f"S{letter}"):
                    return m.group(0)
                if not _matches_existing_tail(f"{digits}0", letter):
                    return m.group(0)
                return f"{digits}0 {_NATO_BY_LETTER[letter]}"

            cur = _R_DIGIT_SIERRA_ZERO_RE.sub(_repl_digit_sierra_zero, cur)

            # R1: Canonical NATO spelling normalization on matched active tails.
            def _repl_r1(m: re.Match[str]) -> str:
                digits = m.group(1)
                w1 = m.group(2).lower()
                w2 = m.group(3).lower() if m.group(3) else ""
                letters = _NATO_WORD_TO_LETTER[w1] + (_NATO_WORD_TO_LETTER[w2] if w2 else "")
                if not _matches_existing_tail(digits, letters):
                    return m.group(0)
                return f"{digits} {' '.join(_NATO_BY_LETTER[c] for c in letters)}"

            return _R1_RE.sub(_repl_r1, cur)

        cur = _apply_tail_rules(text) if tails else text

        if airline_flights:
            alias_to_icao: dict[str, tuple[str, str]] = {}
            for icao in airline_flights:
                names = _ICAO_AIRLINE_TELEPHONY[icao]
                canonical = names[0]
                for alias in names:
                    alias_to_icao[alias.lower()] = (icao, canonical)
            airline_pat = "|".join(
                sorted((re.escape(a) for a in alias_to_icao), key=len, reverse=True)
            )
            airline_re = re.compile(
                rf"\b({airline_pat})\s+(\d{{1,5}}(?:[.\s]+\d{{1,3}})?)\b"
                r"(?!\s*(?:feet|miles|knots|degrees|zulu)\b)",
                re.IGNORECASE,
            )

            def _repl_airline(m: re.Match[str]) -> str:
                raw_digits = m.group(2).strip()
                if "." in raw_digits and re.fullmatch(r"1[123]\d\.\d{1,3}", raw_digits):
                    return m.group(0)
                if (
                    raw_digits.isdigit()
                    and len(raw_digits) == 5
                    and 118 <= int(raw_digits[:3]) <= 136
                    and int(raw_digits[3:]) <= 97
                    and raw_digits[4] in "0257"
                ):
                    return m.group(0)
                alias = m.group(1).lower()
                icao, canonical = alias_to_icao[alias]
                active_nums = airline_flights[icao]
                obs = re.sub(r"[.\s]+", "", raw_digits)
                if obs in active_nums:
                    return f"{canonical} {obs}"
                if len(obs) >= 2:
                    cands = [
                        flt
                        for flt in active_nums
                        if len(flt) >= 2
                        and abs(len(flt) - len(obs)) <= 1
                        and _digit_edit_dist(flt, obs) == 1
                    ]
                    if len(cands) == 1:
                        return f"{canonical} {cands[0]}"
                return m.group(0)

            cur = airline_re.sub(_repl_airline, cur)

        return cur


PLUGINS = (AdsbCallsignCleanupPlugin(),)
