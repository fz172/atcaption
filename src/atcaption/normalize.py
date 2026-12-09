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
