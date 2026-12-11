"""Pluggable transcriber factory and exports.

Backend imports are lazy so that selecting one backend never requires the
heavy dependencies of the others (e.g. the Cohere backend needs a
transformers 5.x environment while the Whisper training stack stays on 4.x).
"""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path

from atcaption.transcribers.base import TranscriptResult, Transcriber

__all__ = [
    "TranscriptResult",
    "Transcriber",
    "create_transcriber",
]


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
    """Instantiate a transcription backend by name.

    Production backend (``crispasr``) resolves entirely inside the shared
    package. The teacher / evaluation backends live in the dev-only ``training``
    package and are reached through a lazy repo-root ``sys.path`` bootstrap, so a
    production install without ``training/`` only loses the non-production
    backends.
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

    # Teacher / eval backends (training-time only) — need the repo root on sys.path.
    from atcaption._training_paths import ensure_training_on_path

    ensure_training_on_path()
    if normalized == "faster-whisper":
        from training.transcribers.faster_whisper_backend import FasterWhisperTranscriber

        return FasterWhisperTranscriber(
            model=model,
            models_dir=models_dir,
            device=device,
            compute_type=compute_type,
            beam_size=beam_size,
        )
    if normalized == "gemini":
        from training.transcribers.gemini_backend import GeminiAudioTranscriber

        return GeminiAudioTranscriber(model=model)
    if normalized == "whisper-cpp":
        from training.transcribers.whisper_cpp_backend import WhisperCppTranscriber

        return WhisperCppTranscriber(model=model, beam_size=beam_size)
    if normalized == "moonshine":
        from training.transcribers.moonshine_backend import MoonshineTranscriber

        return MoonshineTranscriber(model=model, device=device, beam_size=beam_size)
    if normalized in ("cohere-transcribe", "cohere"):
        from training.transcribers.cohere_backend import CohereTranscribeTranscriber

        return CohereTranscribeTranscriber(
            model=model, device=device, beam_size=beam_size, transcript_mode=transcript_mode
        )
    raise ValueError(
        f"Unsupported backend '{backend}'. Expected one of: "
        "crispasr, faster-whisper, gemini, whisper-cpp, moonshine, cohere-transcribe"
    )
