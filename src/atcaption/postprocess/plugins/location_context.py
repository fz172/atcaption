"""Location-aware post-processing plugins (runway validation & airport repair)."""

from __future__ import annotations

import re

from ..base import BasePostProcessor, PostProcessContext, Stage

_RUNWAY_NUM_RE = re.compile(
    r"\b(runway|(?:left|right)\s+(?:base|downwind|crosswind|upwind)"
    r"|(?:short\s+)?final|departing|clear\s+of)\s+(\d{3,5})([lrc])?\b",
    re.IGNORECASE,
)
_RUNWAY_2D_RE = re.compile(
    r"\b(runway|(?:left|right)\s+(?:base|downwind|crosswind|upwind)"
    r"|(?:short\s+)?final|departing|clear\s+of)\s+(\d{2})([lrc])?\b",
    re.IGNORECASE,
)
_RUNWAY_TOKEN_RE = re.compile(r"^0*(\d{1,2})([lrc])?$", re.IGNORECASE)

_FACILITY_SPAN_RE = re.compile(
    r"(^|[.!?]\s+|\b\d{3,6}\s+)"
    r"([a-z][a-z\-']*(?:\s+[a-z][a-z\-']*){0,2})\s+"
    r"(airport|traffic|tower|ground)\b",
    re.IGNORECASE,
)

_FACILITY_STOP_WORDS = frozenset({
    "a", "an", "the", "and", "or", "to", "for", "with", "from", "on", "at", "in",
    "of", "by", "into", "over", "via", "contact", "monitor", "switch", "cleared",
    "clear", "hold", "short", "taxi", "departing", "inbound", "outbound", "my",
    "our", "your", "there", "is", "are", "rv", "new", "one", "two", "three",
    "alpha", "bravo", "charlie", "delta", "echo", "foxtrot", "golf", "hotel",
    "india", "juliet", "juliett", "kilo", "lima", "mike", "november", "oscar",
    "papa", "quebec", "romeo", "sierra", "tango", "uniform", "victor", "whiskey",
    "xray", "yankee", "zulu", "cessna", "skyhawk", "cherokee", "piper", "cirrus",
})


def _levenshtein_chars(a: str, b: str) -> int:
    if not a:
        return len(b)
    if not b:
        return len(a)
    dp = list(range(len(b) + 1))
    for ca in a:
        prev = dp[0]
        dp[0] += 1
        for j, cb in enumerate(b, 1):
            cur = dp[j]
            dp[j] = prev if ca == cb else 1 + min(prev, dp[j], dp[j - 1])
            prev = cur
    return dp[-1]


def _consonant_skeleton(s: str) -> str:
    cleaned = re.sub(r"[^a-z]", "", s.lower())
    if not cleaned:
        return ""
    out = [cleaned[0]]
    for ch in cleaned[1:]:
        if ch not in "aeiouyh" and ch != out[-1]:
            out.append(ch)
    return "".join(out)


def _similarity(a: str, b: str) -> tuple[float, float]:
    a_c = re.sub(r"[^a-z]", "", a.lower())
    b_c = re.sub(r"[^a-z]", "", b.lower())
    if not a_c or not b_c:
        return (0.0, 0.0)
    char_sim = 1.0 - _levenshtein_chars(a_c, b_c) / max(len(a_c), len(b_c))
    sa, sb = _consonant_skeleton(a_c), _consonant_skeleton(b_c)
    skel_sim = 1.0 - _levenshtein_chars(sa, sb) / max(len(sa), len(sb), 1)
    return (char_sim, 0.5 * char_sim + 0.5 * skel_sim)


def _normalize_runway_bases(runways: tuple[str, ...]) -> tuple[str, ...]:
    bases: list[str] = []
    seen: set[str] = set()
    for raw in runways:
        for part in re.split(r"[/,\s]+", raw.strip()):
            m = _RUNWAY_TOKEN_RE.match(part)
            if not m:
                continue
            num = int(m.group(1))
            if 1 <= num <= 36:
                base = str(num)
                if base not in seen:
                    seen.add(base)
                    bases.append(base)
    return tuple(bases)


class RunwayValidatorPlugin(BasePostProcessor):
    """Repair impossible 3–5 digit (and airport-guarded 2-digit) runway numbers."""

    name = "runway_validator"
    stage = Stage.CONTEXT
    order = 56
    modes = frozenset({"display"})

    def process(self, text: str, ctx: PostProcessContext) -> str:
        bases = _normalize_runway_bases(ctx.active_runways)
        if not bases:
            return text

        def _replace(match: re.Match[str]) -> str:
            cue, digits, suffix = match.group(1), match.group(2), match.group(3) or ""
            # Match digits that start or end with a unique active runway base
            # with 1-3 extra prefix/suffix digits (e.g. 414 -> 14, 325 -> 32, 10331 -> 31).
            candidates = [
                b
                for b in bases
                if 1 <= len(digits) - len(b) <= 3
                and (digits.startswith(b) or digits.endswith(b))
            ]
            if len(candidates) != 1:
                return match.group(0)
            return f"{cue} {candidates[0]}{suffix}"

        cur = _RUNWAY_NUM_RE.sub(_replace, text)

        # Guarded 2-digit repair: fire only when the active airport name is spoken
        # cleanly and no other nearby airport appears (protects shared CTAF broadcasts).
        active = " ".join((ctx.active_airport or "").split()).strip()
        if len(active) < 3:
            return cur
        if not re.search(rf"(?<!\w){re.escape(active)}(?!\w)", cur, re.IGNORECASE):
            return cur
        active_key = active.casefold()
        for other in ctx.nearby_airports:
            other_clean = " ".join(other.split()).strip()
            if len(other_clean) < 4 or other_clean.casefold() == active_key:
                continue
            if re.search(rf"(?<!\w){re.escape(other_clean)}(?!\w)", cur, re.IGNORECASE):
                return cur

        base_set = set(bases)

        def _replace_2d(match: re.Match[str]) -> str:
            cue, digits, suffix = match.group(1), match.group(2), match.group(3) or ""
            obs_num = int(digits)
            if str(obs_num) in base_set:
                return match.group(0)
            obs_2d = f"{obs_num:02d}"
            cands = [b for b in bases if _levenshtein_chars(obs_2d, f"{int(b):02d}") == 1]
            if len(cands) != 1:
                return match.group(0)
            return f"{cue} {cands[0]}{suffix}"

        return _RUNWAY_2D_RE.sub(_replace_2d, cur)


class AirportNameRepairPlugin(BasePostProcessor):
    """Conservatively repair near-miss airport names before airport/traffic/tower/ground."""

    name = "airport_name_repair"
    stage = Stage.CONTEXT
    order = 55
    modes = frozenset({"display"})

    def process(self, text: str, ctx: PostProcessContext) -> str:
        raw_cands: list[str] = []
        if ctx.active_airport:
            raw_cands.append(ctx.active_airport)
        raw_cands.extend(ctx.nearby_airports)

        seen: set[str] = set()
        candidates: list[str] = []
        for c in raw_cands:
            cleaned = " ".join(c.split()).strip()
            key = cleaned.casefold()
            if len(cleaned) >= 4 and key not in seen:
                seen.add(key)
                candidates.append(cleaned)
        if not candidates:
            return text

        def _replace(match: re.Match[str]) -> str:
            prefix, span, facility = match.group(1), match.group(2), match.group(3)
            words = span.split()
            # Keep trailing 1..N words as candidate span if leading words are stop-words
            # (e.g. "contact san martine tower" -> keep "contact " untouched).
            idx = 0
            while idx < len(words) and words[idx].lower() in _FACILITY_STOP_WORDS:
                idx += 1
            if idx >= len(words):
                return match.group(0)
            kept_prefix = prefix + (" ".join(words[:idx]) + " " if idx > 0 else "")
            target = " ".join(words[idx:])
            if len(target) < 4 or target.casefold() in seen:
                return match.group(0)

            scored: list[tuple[float, float, str]] = []
            for cand in candidates:
                char_sim, combo = _similarity(target, cand)
                scored.append((max(char_sim, combo), char_sim, cand))
            scored.sort(key=lambda t: (t[0], t[1]), reverse=True)
            best_score, best_char, best_cand = scored[0]
            second_score = scored[1][0] if len(scored) > 1 else 0.0

            if best_score >= 0.72 and best_char >= 0.58 and (best_score - second_score) >= 0.08:
                return f"{kept_prefix}{best_cand} {facility}"
            return match.group(0)

        return _FACILITY_SPAN_RE.sub(_replace, text)


PLUGINS = (RunwayValidatorPlugin(), AirportNameRepairPlugin())
