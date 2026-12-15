"""Metadata parsing and generic radio prompt definitions for LiveATC archives."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

# LiveATC archive stems come in two generations:
#   legacy:  KPAO2-Twr-Dec-07-2026-1600Z.mp3             (mount + facility)
#   current: KLGB1-ES-Twr1-119.400-Dec-11-2026-1830Z.mp3 (sub-facility + frequency; dots allowed)
#            KMRY-Dec-11-2026-1800Z.mp3                  (facility omitted entirely)
# so the facility segment is optional and may contain dots (e.g. radio frequencies).
_LIVEATC_STEM_RE = re.compile(
    r"^(?P<mount>(?P<airport>[A-Z0-9]{3,4})\d*)"
    r"(?:-(?P<facility>[A-Za-z0-9][A-Za-z0-9._-]*))?"
    r"-(?P<month>[A-Z][a-z]{2})-(?P<day>\d{2})-(?P<year>\d{4})"
    r"-(?P<utc_time>\d{4})Z$"
)


# Canonical column schema for the draft / dataset CSV that flows through the
# whole pipeline (transcribe -> audit -> package -> eval). Shared because both
# the production ``transcribe`` command (src/atcaption) and the training-side
# eval/captions modules (training/) read and write this schema.
DRAFT_FIELDNAMES = [
    "clip_id",
    "wav_path",
    "source_file",
    "airport",
    "facility",
    "recording_date",
    "utc_time",
    "start_ms",
    "end_ms",
    "duration_sec",
    "backend",
    "model_id",
    "draft_transcription",
    "normalized_transcription",
    "avg_logprob",
    "no_speech_prob",
    "compression_ratio",
    "latency_sec",
    "audit_status",
]


@dataclass(frozen=True)
class ArchiveMeta:
    """Parsed metadata from a LiveATC archive filename."""

    source_file: str
    source_path: str
    airport: str
    mount: str
    facility: str
    recording_date: str
    utc_time: str


# Generic US FAA radio prompt, drafted from phraseology frequency analysis of the
# 1,099 human-audited training transcripts (112 tokens, 25% of whisper's 448-token
# decoder context). Airport-specific prompts were removed on purpose: the tool
# targets arbitrary airports, and place-specific content (names, runways, local
# callsigns) biases results and contaminates frozen-benchmark evaluations.
DEFAULT_PROMPT: str = (
    "US FAA air traffic control and CTAF radio transmission: Tower, Ground, Approach, "
    "Departure, Center, cleared to land, cleared for takeoff, cleared ILS approach, "
    "hold short, line up and wait, contact tower, taxi, turn left heading, fly heading, "
    "descend and maintain, climb and maintain, expect further clearance, roger, traffic, "
    "downwind, base, final, localizer, altimeter 29.92 inches of mercury, dew point, "
    "squawk 1200, wind 270 at 10, flight level, ATIS."
)


def parse_liveatc_filename(path: Path) -> ArchiveMeta:
    """Parse airport, facility, ISO date, and UTC time from a LiveATC archive filename."""
    stem = path.stem
    match = _LIVEATC_STEM_RE.match(stem)
    if not match:
        return ArchiveMeta(
            source_file=path.name,
            source_path=str(path),
            airport="UNKNOWN",
            mount="UNKNOWN",
            facility="UNKNOWN",
            recording_date="UNKNOWN",
            utc_time="UNKNOWN",
        )

    month = match.group("month")
    day = match.group("day")
    year = match.group("year")
    try:
        iso_date = datetime.strptime(f"{month}-{day}-{year}", "%b-%d-%Y").strftime("%Y-%m-%d")
    except ValueError:
        iso_date = f"{year}-{month}-{day}"

    return ArchiveMeta(
        source_file=path.name,
        source_path=str(path),
        airport=match.group("airport").upper(),
        mount=match.group("mount").upper(),
        facility=match.group("facility") or "UNKNOWN",
        recording_date=iso_date,
        utc_time=f"{match.group('utc_time')}Z",
    )


def get_prompt_for_airport(airport: str, custom_prompt: str | None = None) -> str:
    """Return a custom prompt if provided, otherwise the generic US FAA radio prompt.

    The ``airport`` argument is accepted for API compatibility but intentionally
    ignored: prompts must stay airport-agnostic so results are comparable across
    arbitrary airports and frozen benchmarks stay uncontaminated.
    """
    if custom_prompt and custom_prompt.strip():
        return custom_prompt.strip()
    return DEFAULT_PROMPT
