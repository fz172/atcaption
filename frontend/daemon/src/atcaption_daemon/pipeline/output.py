"""Output pipeline wiring (REQUIREMENTS §6.5, task P1.7).

The §6.5 chain after greedy decode:

    degeneration guard → plugin post-processing → (regex highlighter → UI)

The highlighter is UI-side (Flutter, P3) — the daemon's job ends at producing
clean, post-processed final text plus the truncation flag for diagnostics.

**B4 semantics (decided, §14):**

* **Partials**: guard only (cheap; prevents junk partials reaching the UI).
  No post-normalize — mid-stream digit normalization would flicker as tokens
  arrive ("two seven" → "27" → more words).
* **Finals**: guard (with the duration-scaled length cap, same argument the
  batch backend passes) **then** post-processing via the shared
  ``atcaption.postprocess`` plugin pipeline.

Both stages come from the shared ``atcaption`` package via
:mod:`atcaption_daemon.shared` (B10 runtime loading — never a Pi venv
install of the heavy distribution).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from atcaption_daemon import shared

__all__ = ["ProcessedTranscript", "process_final", "process_partial"]


@dataclass(frozen=True, slots=True)
class ProcessedTranscript:
    """A finalized transcript through the §6.5 pipeline.

    ``truncated`` is True when the degeneration guard cut the text (the UI
    shows a continuation hint; diagnostics record it, §9).
    """

    raw: str
    text: str
    truncated: bool


def process_partial(raw: str, *, src_dir: str | None = None) -> str:
    """Guard-only path for partial transcripts (B4)."""
    text, _ = shared.guard_transcript(raw, src_dir)
    return text


def process_final(
    raw: str,
    *,
    duration_sec: float | None = None,
    src_dir: str | None = None,
    context: Any | None = None,
    mode: str = "display",
    pipeline: Any | None = None,
) -> ProcessedTranscript:
    """Full finals path: guard (duration-capped) → plugin post-process (§6.5, B4)."""
    guarded, truncated = shared.guard_transcript(raw, src_dir, duration_sec=duration_sec)
    processed = shared.postprocess_text(
        guarded,
        context=context,
        mode=mode,
        pipeline=pipeline,
        src_dir=src_dir,
    )
    return ProcessedTranscript(raw=raw, text=processed, truncated=truncated)
