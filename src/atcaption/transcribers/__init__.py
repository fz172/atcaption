"""Pluggable transcriber factory and exports."""

from __future__ import annotations

from pathlib import Path

from atcaption.transcribers.base import TranscriptResult, Transcriber
from atcaption.transcribers.faster_whisper_backend import FasterWhisperTranscriber
from atcaption.transcribers.gemini_backend import GeminiAudioTranscriber
from atcaption.transcribers.whisper_cpp_backend import WhisperCppTranscriber

__all__ = [
    "FasterWhisperTranscriber",
    "GeminiAudioTranscriber",
    "TranscriptResult",
    "Transcriber",
    "WhisperCppTranscriber",
    "create_transcriber",
]


def create_transcriber(
    backend: str,
    model: str,
    models_dir: Path = Path("models"),
    device: str = "cpu",
    compute_type: str = "int8",
    beam_size: int = 5,
) -> Transcriber:
    """Instantiate a transcription backend by name."""
    normalized = backend.strip().lower()
    if normalized == "faster-whisper":
        return FasterWhisperTranscriber(
            model=model,
            models_dir=models_dir,
            device=device,
            compute_type=compute_type,
            beam_size=beam_size,
        )
    if normalized == "gemini":
        return GeminiAudioTranscriber(model=model)
    if normalized == "whisper-cpp":
        return WhisperCppTranscriber(model=model, beam_size=beam_size)
    raise ValueError(f"Unsupported backend '{backend}'. Expected one of: faster-whisper, gemini, whisper-cpp")
