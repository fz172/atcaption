"""Base interface for pluggable Stage 4 transcription backends."""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class TranscriptResult:
    """Standardized transcription output across ASR and multimodal LLM backends."""

    text: str
    avg_logprob: float | None
    no_speech_prob: float | None
    compression_ratio: float | None
    latency_sec: float
    backend: str
    model_id: str
    degeneration_truncated: bool = False


class Transcriber(ABC):
    """Abstract base class for pluggable audio transcription backends."""

    backend_name: str
    model_id: str

    @abstractmethod
    def transcribe(self, wav_path: Path, prompt: str | None = None) -> TranscriptResult:
        """Transcribe a single 16 kHz mono WAV clip with an optional domain prompt."""
