"""Domain-aware multi-candidate N-best reranker for ATC transcripts (pure stdlib)."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Sequence

from .base import PostProcessContext, PostProcessPipeline
from .plugins.adsb_callsign import (
    _ICAO_AIRLINE_TELEPHONY,
    parse_airline_callsign,
    parse_faa_n_tail,
)

__all__ = [
    "Candidate",
    "CandidateScore",
    "RerankResult",
    "score_atc_domain",
    "rerank_candidates",
]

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

_RUNWAY_RE = re.compile(
    r"\b(?:runway|final|short\s+of|hold\s+short\s+of|line\s+up\s+and\s+wait(?:\s+runway)?)"
    r"\s+(\d{1,2}[LRC]?)\b",
    re.IGNORECASE,
)
_FREQ_CUE_VAL_RE = re.compile(
    r"\b(?:contact|monitor|switch|over(?:\s+to)?|frequency|tower|ground|approach|departure|center|unicom|ctaf|atis)"
    r"(?:\s+[a-z]+){0,2}\s+(\d{2,3}\.\d{1,3})\b",
    re.IGNORECASE,
)
_TW_COMPACT_RE = re.compile(
    r"\b(?:via|taxiway|hold\s+short(?:\s+of)?|short\s+of|exit(?:\s+(?:on|at))?|"
    r"turn\s+(?:left|right)(?:\s+(?:on|at))?|on)\s+([A-Z]\d{1,2})\b"
)
_TW_SPOKEN_RE = re.compile(
    rf"\b(?:via|taxiway|hold\s+short(?:\s+of)?|short\s+of|exit(?:\s+(?:on|at))?|"
    rf"turn\s+(?:left|right)(?:\s+(?:on|at))?|on)\s+({_NATO_PAT})\s+(\d{{1,2}})\b",
    re.IGNORECASE,
)
_TAIL_SPOKEN_RE = re.compile(
    rf"\b(?:november\s+)?(\d{{1,5}})\s+({_NATO_PAT})(?:\s+({_NATO_PAT}))?\b",
    re.IGNORECASE,
)
_TAIL_COMPACT_RE = re.compile(r"\bN?([1-9]\d{0,4})([A-HJ-NP-Z]{1,2})\b")
_AIRLINE_ALIAS_TO_ICAO: dict[str, str] = {
    alias.lower(): icao
    for icao, names in _ICAO_AIRLINE_TELEPHONY.items()
    for alias in names
}
_AIRLINE_PAT = "|".join(sorted((re.escape(a) for a in _AIRLINE_ALIAS_TO_ICAO), key=len, reverse=True))
_AIRLINE_RE = re.compile(rf"\b({_AIRLINE_PAT})\s+(\d{{1,4}})\b", re.IGNORECASE)
_NON_OCTAL_SQUAWK_RE = re.compile(r"\bsquawk\s+\d*[89]\d*\b", re.IGNORECASE)
_BAD_HEADING_RE = re.compile(r"\bheading\s+(?:36[1-9]|3[7-9]\d|[4-9]\d\d)\b", re.IGNORECASE)
_OVERLONG_N_RE = re.compile(r"\b(?:N\d{6,}|November\s+\d{6,})\b", re.IGNORECASE)


@dataclass(frozen=True, slots=True)
class Candidate:
    """One N-best STT hypothesis with decoder log-prob / beam score."""

    text: str
    score: float = 0.0


@dataclass(frozen=True, slots=True)
class CandidateScore:
    """Detailed domain + decoder scoring breakdown for one N-best candidate."""

    index: int
    raw_text: str
    processed_text: str
    decoder_score: float
    domain_score: float
    total_score: float
    reasons: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class RerankResult:
    """Winning candidate plus per-candidate audit trail."""

    best_text: str
    best_index: int
    scores: tuple[CandidateScore, ...]


def _extract_tail_signatures(text: str) -> set[tuple[str, str]]:
    """Return {(digits, letters)} tail signatures present in ``text``."""
    sigs: set[tuple[str, str]] = set()
    for m in _TAIL_SPOKEN_RE.finditer(text):
        l1 = _NATO_TO_LETTER[m.group(2).lower()]
        l2 = _NATO_TO_LETTER[m.group(3).lower()] if m.group(3) else ""
        sigs.add((m.group(1), l1 + l2))
    for m in _TAIL_COMPACT_RE.finditer(text):
        sigs.add((m.group(1), m.group(2)))
    return sigs


def _other_nearby_airport_named(text: str, ctx: PostProcessContext) -> bool:
    active_norm = (ctx.active_airport or "").strip().lower()
    for ap in ctx.nearby_airports:
        ap_norm = ap.strip().lower()
        if ap_norm and ap_norm != active_norm:
            if re.search(rf"\b{re.escape(ap_norm)}\b", text, re.IGNORECASE):
                return True
    return False


def score_atc_domain(text: str, ctx: PostProcessContext) -> tuple[float, tuple[str, ...]]:
    """Score a transcript against local airport context, ADS-B traffic, and ATC physics."""
    if not text:
        return 0.0, ()

    score = 0.0
    reasons: list[str] = []
    sigs = _extract_tail_signatures(text)
    other_ap = _other_nearby_airport_named(text, ctx)

    # 1. Ownship callsign match (+2.0)
    if ctx.callsign:
        own_parsed = parse_faa_n_tail(ctx.callsign)
        if own_parsed is not None:
            fd, lt = own_parsed[1], own_parsed[2]
            if any((fd == d or (len(fd) >= 3 and fd.endswith(d))) and lt == l for d, l in sigs):
                score += 2.0
                reasons.append(f"+2.0 ownship:{ctx.callsign}")
        elif re.search(rf"\b{re.escape(ctx.callsign)}\b", text, re.IGNORECASE):
            score += 2.0
            reasons.append(f"+2.0 ownship:{ctx.callsign}")

    # 2. Nearby ADS-B / session callsigns (+1.5 each, capped at +4.5)
    if ctx.nearby_callsigns:
        matched_nearby: set[str] = set()
        airline_active: dict[str, set[str]] = {}
        tail_entries: list[tuple[str, str, str]] = []
        for cs in ctx.nearby_callsigns:
            parsed_n = parse_faa_n_tail(cs)
            if parsed_n is not None:
                tail_entries.append((parsed_n[0], parsed_n[1], parsed_n[2]))
                continue
            parsed_al = parse_airline_callsign(cs)
            if parsed_al is not None:
                _cs, icao, flt = parsed_al
                airline_active.setdefault(icao, set()).add(flt)

        for full_cs, fd, lt in tail_entries:
            if any((fd == d or (len(fd) >= 3 and fd.endswith(d))) and lt == l for d, l in sigs):
                matched_nearby.add(full_cs)

        if airline_active:
            for m in _AIRLINE_RE.finditer(text):
                icao = _AIRLINE_ALIAS_TO_ICAO.get(m.group(1).lower())
                if icao and m.group(2) in airline_active.get(icao, ()):
                    matched_nearby.add(f"{icao}{m.group(2)}")

        if matched_nearby:
            bonus = min(4.5, 1.5 * len(matched_nearby))
            score += bonus
            reasons.append(f"+{bonus:.1f} nearby:{','.join(sorted(matched_nearby))}")

    # 3. Active runways (+1.0 valid, -1.0 impossible when no other airport named)
    if ctx.active_runways and not other_ap:
        rw_set = {r.upper() for r in ctx.active_runways}
        rw_nums = {r.rstrip("LRC") for r in rw_set}
        for m in _RUNWAY_RE.finditer(text):
            obs = m.group(1).upper()
            obs_num = obs.rstrip("LRC")
            if obs in rw_set or (obs == obs_num and obs_num in rw_nums):
                score += 1.0
                reasons.append(f"+1.0 rwy:{obs}")
            elif 1 <= int(obs_num) <= 36:
                score -= 1.0
                reasons.append(f"-1.0 bad_rwy:{obs}")

    # 4. Active frequencies (+1.0 valid local freq, -0.5 out-of-band VHF)
    if ctx.active_frequencies:
        freq_vals: set[float] = set()
        for f in ctx.active_frequencies:
            try:
                freq_vals.add(round(float(f), 3))
            except ValueError:
                pass
        for m in _FREQ_CUE_VAL_RE.finditer(text):
            try:
                val = round(float(m.group(1)), 3)
            except ValueError:
                continue
            if any(abs(val - fv) <= 0.006 for fv in freq_vals):
                score += 1.0
                reasons.append(f"+1.0 freq:{m.group(1)}")
            elif val < 118.0 or val > 136.995:
                score -= 0.5
                reasons.append(f"-0.5 oob_freq:{m.group(1)}")

    # 5. Active taxiways (+0.5 valid alnum taxiway, -0.5 impossible alnum taxiway)
    if ctx.active_taxiways and not other_ap:
        tw_set = {t.upper() for t in ctx.active_taxiways}
        for m in _TW_COMPACT_RE.finditer(text):
            tok = m.group(1).upper()
            if tok in tw_set:
                score += 0.5
                reasons.append(f"+0.5 twy:{tok}")
            else:
                score -= 0.5
                reasons.append(f"-0.5 bad_twy:{tok}")
        for m in _TW_SPOKEN_RE.finditer(text):
            word = m.group(1).lower()
            if word == "november":
                continue
            tok = f"{_NATO_TO_LETTER[word]}{m.group(2)}"
            if tok in tw_set:
                score += 0.5
                reasons.append(f"+0.5 twy:{tok}")
            else:
                score -= 0.5
                reasons.append(f"-0.5 bad_twy:{tok}")

    # 6. Active airport name (+0.5)
    if ctx.active_airport:
        if re.search(rf"\b{re.escape(ctx.active_airport)}\b", text, re.IGNORECASE):
            score += 0.5
            reasons.append(f"+0.5 ap:{ctx.active_airport}")

    # 7. ATC physics sanity (-1.0 each)
    if _NON_OCTAL_SQUAWK_RE.search(text):
        score -= 1.0
        reasons.append("-1.0 non_octal_squawk")
    if _BAD_HEADING_RE.search(text):
        score -= 1.0
        reasons.append("-1.0 bad_heading")
    if _OVERLONG_N_RE.search(text):
        score -= 1.0
        reasons.append("-1.0 overlong_tail")

    return score, tuple(reasons)


def _normalize_candidate(entry: Candidate | str | tuple[str, float]) -> Candidate:
    if isinstance(entry, Candidate):
        return entry
    if isinstance(entry, str):
        return Candidate(text=entry, score=0.0)
    return Candidate(text=str(entry[0]), score=float(entry[1]))


def rerank_candidates(
    candidates: Sequence[Candidate | str | tuple[str, float]],
    ctx: PostProcessContext,
    *,
    pipeline: PostProcessPipeline | None = None,
    decoder_weight: float = 1.0,
) -> RerankResult:
    """Post-process and score N-best beam hypotheses against ``ctx``."""
    if not candidates:
        return RerankResult(best_text="", best_index=0, scores=())

    if pipeline is None:
        from . import default_pipeline

        pipeline = default_pipeline()

    cands = [_normalize_candidate(c) for c in candidates]
    if len(cands) == 1:
        proc = pipeline.run(cands[0].text, ctx)
        dom, reasons = score_atc_domain(proc, ctx)
        cs = CandidateScore(
            index=0,
            raw_text=cands[0].text,
            processed_text=proc,
            decoder_score=cands[0].score,
            domain_score=dom,
            total_score=decoder_weight * cands[0].score + dom,
            reasons=reasons,
        )
        return RerankResult(best_text=proc, best_index=0, scores=(cs,))

    scored: list[CandidateScore] = []
    best_idx = 0
    best_total = float("-inf")
    for idx, cand in enumerate(cands):
        proc = pipeline.run(cand.text, ctx)
        dom, reasons = score_atc_domain(proc, ctx)
        total = decoder_weight * cand.score + dom
        scored.append(
            CandidateScore(
                index=idx,
                raw_text=cand.text,
                processed_text=proc,
                decoder_score=cand.score,
                domain_score=dom,
                total_score=total,
                reasons=reasons,
            )
        )
        if total > best_total:
            best_total = total
            best_idx = idx

    return RerankResult(
        best_text=scored[best_idx].processed_text,
        best_index=best_idx,
        scores=tuple(scored),
    )
