"""Basic transcript cleanup plugin (timestamps, bracketed tags, whitespace)."""

from __future__ import annotations

import re

from ..base import BasePostProcessor, PostProcessContext, Stage

_TIMESTAMP_TOKEN_RE = re.compile(r"<\|[^|>]+\|>")
_BRACKET_TAG_RE = re.compile(r"\[[^\]]*\]")
_WHITESPACE_RE = re.compile(r"\s+")


class TranscriptCleanPlugin(BasePostProcessor):
    """Strip model special/timestamp tokens (<|...|>) and bracketed non-speech tags ([...])."""

    name = "transcript_clean"
    stage = Stage.CLEAN
    order = 10
    modes = frozenset({"eval", "display"})

    def process(self, text: str, ctx: PostProcessContext) -> str:
        cleaned = _TIMESTAMP_TOKEN_RE.sub(" ", text)
        cleaned = _BRACKET_TAG_RE.sub(" ", cleaned)
        return _WHITESPACE_RE.sub(" ", cleaned).strip()


PLUGINS = (TranscriptCleanPlugin(),)
