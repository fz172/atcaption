"""Teacher / evaluation transcriber backends (training-time only).

These are the non-production ASR backends used for draft auto-labeling and
frozen-benchmark baselines: faster-whisper, whisper.cpp, Moonshine, Gemini,
and Cohere Transcribe 2 (HF Transformers). The production backend
(CrispASR GGUF) lives in the shared ``atcaption.transcribers`` package and is
reached by delegation below — the dependency runs one way only
(training -> shared); this package is never imported by ``atcaption``.

All backends subclass ``atcaption.transcribers.base.Transcriber``.
"""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path

from atcaption.transcribers.base import TranscriptResult, Transcriber

__all__ = [
    "TranscriptResult",
    "Transcriber",
    "TEACHER_BACKENDS",
    "create_teacher_transcriber",
]

TEACHER_BACKENDS = (
    "faster-whisper",
    "gemini",
    "whisper-cpp",
    "moonshine",
    "cohere-transcribe",
    "crispasr",
)


def create_teacher_transcriber(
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
    """Instantiate a training-side transcription backend by name.

    Teacher / eval backends resolve here; ``crispasr`` delegates to the shared
    production factory. Backend imports are lazy so selecting one never pulls
    the heavy dependencies of the others (e.g. the Cohere backend needs a
    transformers 5.x environment while the Whisper stack stays on 4.x).
    """
    normalized = backend.strip().lower()

    if normalized == "crispasr":
        from atcaption.transcribers import create_transcriber

        return create_transcriber(
            backend="crispasr",
            model=model,
            beam_size=beam_size,
            transcript_mode=transcript_mode,
            hotwords=hotwords,
            hotwords_file=hotwords_file,
            hotwords_files=hotwords_files,
        )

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
        f"Unsupported backend '{backend}'. Expected one of: {', '.join(TEACHER_BACKENDS)}"
    )
