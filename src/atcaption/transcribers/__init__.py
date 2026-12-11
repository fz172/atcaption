"""Pluggable transcriber factory and exports (production surface).

The shared package provides exactly one backend: ``crispasr`` (CrispASR GGUF,
the product STT engine). Teacher / evaluation backends (faster-whisper,
whisper.cpp, Moonshine, Gemini, Cohere-HF) are dev-only and live in the
``atcaption-training`` distribution — this package never imports them.

Backend imports are lazy so that importing this module never pulls heavy
dependencies (torch, transformers, ...) until a backend is actually built.
"""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path

from atcaption.transcribers.base import TranscriptResult, Transcriber

__all__ = [
    "TranscriptResult",
    "Transcriber",
    "create_transcriber",
    "resolve_beam_size",
]

PRODUCTION_BACKENDS = ("crispasr",)


def resolve_beam_size(beam_size: int | None, backend: str | None) -> int:
    """Per-backend beam default.

    CrispASR defaults to greedy (1): hotword biasing is disabled under beam
    search, and greedy is ~2x faster with ~0 WER cost for Cohere CT2. Other
    backends keep the historical beam-5 default.
    """
    if beam_size is not None:
        return beam_size
    return 1 if (backend or "").strip().lower() == "crispasr" else 5


def create_transcriber(
    backend: str,
    model: str,
    models_dir: Path = Path("models"),
    device: str = "cpu",
    compute_type: str = "int8",
    beam_size: int = 5,
    transcript_mode: str = "verbatim",
    hotwords: str | None = None,
    hotwords_file: Path | None = None,
    hotwords_files: Sequence[Path] | None = None,
) -> Transcriber:
    """Instantiate the production transcription backend (``crispasr``).

    A production install ships nothing else on purpose: the dev-time teacher
    backends live in the separate ``atcaption-training`` distribution
    (``atcaption-train`` CLI), which depends on this package — never the
    reverse.
    """
    normalized = backend.strip().lower()
    if normalized == "crispasr":
        from atcaption.transcribers.crispasr_backend import CrispAsrTranscriber

        return CrispAsrTranscriber(
            model=model,
            beam_size=beam_size,
            transcript_mode=transcript_mode,
            hotwords=hotwords,
            hotwords_file=hotwords_file,
            hotwords_files=hotwords_files,
        )

    raise ValueError(
        f"Unsupported backend '{backend}' for the production package "
        f"(available: {', '.join(PRODUCTION_BACKENDS)}). Teacher / evaluation "
        "backends (faster-whisper, gemini, whisper-cpp, moonshine, "
        "cohere-transcribe) live in the dev-only atcaption-training CLI "
        "('atcaption-train')."
    )
