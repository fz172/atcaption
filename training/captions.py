"""Parsing and normalization for YouTube auto-caption reference files.

Caption files (e.g. AirTrafficVisualised channel captions) are Markdown with
``[MM:SS]``-timestamped lines covering narration plus ATC audio. Two jobs live
here:

1. Normalize letter-code forms (N-registrations, standalone letters, ICAO-style
   codes) to spoken NATO phonetics, matching the audited-corpus convention
   (``N86WT`` -> ``November 86 Whiskey Tango``, ``HPN`` -> ``Hotel Papa
   November``).
2. Map timestamped caption lines onto VAD segments from a segments manifest so
   captions can serve as a comparison reference during audit.
"""

from __future__ import annotations

import csv
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, Sequence

from atcaption.metadata import DRAFT_FIELDNAMES

_LETTER_TO_NATO = {
    "A": "alpha",
    "B": "bravo",
    "C": "charlie",
    "D": "delta",
    "E": "echo",
    "F": "foxtrot",
    "G": "golf",
    "H": "hotel",
    "I": "india",
    "J": "juliet",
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
    "X": "xray",
    "Y": "yankee",
    "Z": "zulu",
}

# Standalone "A" and "I" are the article and the pronoun in narration text,
# not letter callouts, so they are left untouched.
_FUNCTION_WORDS = {"A", "I"}

# N-registrations: "N86WT", "N 383 SS" -> November + digits + NATO letters.
_N_REGISTRATION_RE = re.compile(r"(?<![A-Za-z0-9])N\s?(\d{1,4})\s?([A-Z]{1,4})(?![A-Za-z0-9])")

# Attached digit+letter callsign suffixes: "32Z" -> "32 Zulu", "268CT" ->
# "268 Charlie Tango". Requires no space, so "400 DC" (District of Columbia)
# is left alone; letters glued to digits like "M35" are model designations.
_DIGIT_LETTER_SUFFIX_RE = re.compile(r"(?<![A-Za-z0-9])(\d{1,4})([A-Z]{1,4})(?![A-Za-z0-9])")

# Standalone uppercase single letters. The function words "A" (article) and
# "I" (pronoun) are never converted; letters adjacent to digits/other letters
# belong to words or identifiers, not letter callouts; "X." abbreviations are
# skipped via the trailing-period guard.
_STANDALONE_LETTER_RE = re.compile(r"(?<![A-Za-z0-9])([A-Z])(?![A-Za-z0-9])(?!\.)")

_TIMESTAMP_RE = re.compile(r"^\[(\d{1,2}:\d{2}(?::\d{2})?(?:\.\d+)?)\]\s*")

# Editor annotations like "*(Radio exchange — ... approximate ...)*" prefixed to
# a caption line's text; stripped so reference text stays clean transcript.
_ANNOTATION_RE = re.compile(r"^\*\([^)]*\)\*\s*")


def _nato_title(word: str) -> str:
    """Spell out a letter run as title-cased NATO words, e.g. "WT" -> "Whiskey Tango"."""
    return " ".join(_LETTER_TO_NATO[ch].capitalize() for ch in word.upper())


def normalize_caption_text(text: str, expand_codes: Sequence[str] = ()) -> str:
    """Convert letter-code forms to spoken NATO phonetics.

    - N-registrations: ``N86WT`` -> ``November 86 Whiskey Tango``
    - Digit+letter callsign suffixes: ``32Z`` -> ``32 Zulu`` (attached only)
    - Standalone uppercase letters: ``C`` -> ``Charlie`` (article ``A`` and
      pronoun ``I`` kept as-is)
    - Codes listed in *expand_codes*: ``HPN`` -> ``Hotel Papa November``
    """
    text = _N_REGISTRATION_RE.sub(
        lambda m: f"November {m.group(1)} {_nato_title(m.group(2))}", text
    )
    text = _DIGIT_LETTER_SUFFIX_RE.sub(
        lambda m: f"{m.group(1)} {_nato_title(m.group(2))}", text
    )
    text = _STANDALONE_LETTER_RE.sub(
        lambda m: m.group(1) if m.group(1) in _FUNCTION_WORDS else _nato_title(m.group(1)),
        text,
    )
    for code in expand_codes:
        code = code.strip().upper()
        if not code:
            continue
        pattern = re.compile(rf"(?<![A-Za-z]){re.escape(code)}(?![A-Za-z])")
        text = pattern.sub(_nato_title(code), text)
    return text


@dataclass(frozen=True)
class CaptionLine:
    """One ``[MM:SS]``-timestamped caption line."""

    start_sec: float
    text: str


# Caption-line duration heuristic: text is spoken from its timestamp until the
# next line's timestamp, but a long caption gap usually means the captioner
# skipped audio (music, silence, or radio the subtitle track dropped), not
# that one line was spoken for minutes. Cap the span by an estimated read
# duration (~1 word/sec for radio speech with pauses, 3s floor).
_WORDS_PER_SEC = 1.0
_MIN_LINE_SPAN_SEC = 3.0


def parse_caption_lines(text: str) -> list[CaptionLine]:
    """Extract timestamped lines from caption Markdown; headers/prose are ignored."""
    lines: list[CaptionLine] = []
    for raw in text.splitlines():
        stripped = raw.strip()
        match = _TIMESTAMP_RE.match(stripped)
        if match is None:
            continue
        seconds = 0.0
        for part in match.group(1).split(":"):
            seconds = seconds * 60 + float(part)
        body = stripped[match.end() :].strip()
        body = _ANNOTATION_RE.sub("", body, count=1).strip()
        if body:
            lines.append(CaptionLine(start_sec=seconds, text=body))
    return lines


def caption_reference_rows(
    caption_lines: Sequence[CaptionLine],
    manifest_rows: Iterable[dict[str, str]],
    *,
    model_id: str,
    offset_sec: float = 0.0,
) -> list[dict[str, str]]:
    """Assign caption lines to VAD clips by spoken-span overlap.

    Each caption line is treated as spoken from its timestamp until the next
    line's timestamp, capped by an estimated read duration (~1 word/sec) so
    long caption gaps — where the captioner skipped audio — don't attribute
    one line's text to minutes of unrelated clips. Caption timestamps are
    shifted by *offset_sec* so that ``clip_time = caption_time - offset_sec``
    (use a positive offset when the captions are relative to a longer source
    recording and the clip starts *offset_sec* into it). Every clip receives
    the full text of each line whose span intersects its window.
    """
    spans: list[tuple[float, float, str]] = []
    for idx, line in enumerate(caption_lines):
        start = line.start_sec - offset_sec
        word_estimate = max(len(line.text.split()) / _WORDS_PER_SEC, _MIN_LINE_SPAN_SEC)
        if idx + 1 < len(caption_lines):
            gap = caption_lines[idx + 1].start_sec - offset_sec - start
            end = start + min(gap, word_estimate)
        else:
            end = start + word_estimate
        spans.append((start, max(end, start + 0.1), line.text))

    rows: list[dict[str, str]] = []
    for row in manifest_rows:
        win_start = int(row["start_ms"]) / 1000.0
        win_end = int(row["end_ms"]) / 1000.0
        parts = [text for span_start, span_end, text in spans if span_start <= win_end and span_end > win_start]
        caption_text = " ".join(parts)
        out_row = {key: "" for key in DRAFT_FIELDNAMES}
        out_row.update(
            {
                "clip_id": row["clip_id"],
                "wav_path": row["wav_path"],
                "source_file": row["source_file"],
                "airport": row.get("airport", "UNKNOWN"),
                "facility": row.get("facility", "UNKNOWN"),
                "recording_date": row.get("recording_date", "UNKNOWN"),
                "utc_time": row.get("utc_time", "UNKNOWN"),
                "start_ms": row["start_ms"],
                "end_ms": row["end_ms"],
                "duration_sec": row["duration_sec"],
                "backend": "captions",
                "model_id": model_id,
                "draft_transcription": caption_text,
                "normalized_transcription": caption_text,
            }
        )
        rows.append(out_row)
    return rows


def write_merged_csv(path: Path, new_rows: Sequence[dict[str, str]]) -> int:
    """Merge *new_rows* into an existing draft-schema CSV by clip_id.

    Existing rows with the same clip_id are replaced; the rest are preserved.
    Returns the number of new clip_ids added (excluding replacements).
    """
    existing: list[dict[str, str]] = []
    if path.exists():
        with open(path, newline="", encoding="utf-8") as f:
            reader = csv.DictReader(f)
            fieldnames = list(reader.fieldnames or [])
            existing = list(reader)
    else:
        fieldnames = list(DRAFT_FIELDNAMES)
    for col in DRAFT_FIELDNAMES:
        if col not in fieldnames:
            fieldnames.append(col)

    known_ids = {row.get("clip_id", "") for row in existing}
    added = sum(1 for row in new_rows if row.get("clip_id", "") not in known_ids)
    merged: dict[str, dict[str, str]] = {row.get("clip_id", ""): row for row in existing}
    for row in new_rows:
        merged[row.get("clip_id", "")] = row

    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_suffix(path.suffix + ".tmp")
    with open(tmp_path, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames, extrasaction="ignore")
        writer.writeheader()
        for row in merged.values():
            writer.writerow(row)
    tmp_path.replace(path)
    return added