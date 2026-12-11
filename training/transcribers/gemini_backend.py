"""Pluggable Gemini multimodal audio transcription backend."""

from __future__ import annotations

import os
import time
from pathlib import Path

from atcaption.transcribers.base import TranscriptResult, Transcriber

_DEFAULT_GEMINI_INSTRUCTIONS = (
    "Transcribe this single US FAA air traffic control VHF radio transmission verbatim. "
    "Use standard aviation digits for altitudes, headings, runways, wind, squawk codes, "
    "altimeter settings, and frequencies (e.g., '270', '29.92', '135.15', 'runway 31'). "
    "Do not include timestamps, speaker labels, explanations, or bracketed tags like [static]. "
    "Return only the plain-text transcription."
)


class GeminiAudioTranscriber(Transcriber):
    """Gemini audio LLM transcriber using the google-genai SDK."""

    backend_name = "gemini"

    def __init__(self, model: str = "gemini-2.5-flash", api_key: str | None = None) -> None:
        try:
            from google import genai
            from google.genai import types
        except ImportError as exc:
            raise ImportError(
                "Gemini backend requires the optional 'google-genai' dependency. "
                "Install it with: uv sync --extra gemini"
            ) from exc

        resolved_key = api_key or os.environ.get("GEMINI_API_KEY")
        if not resolved_key:
            raise RuntimeError(
                "GEMINI_API_KEY environment variable is not set. "
                "Export GEMINI_API_KEY before running with --backend gemini."
            )

        self.model_id = model
        self._types = types
        self._client = genai.Client(api_key=resolved_key)

    def transcribe(self, wav_path: Path, prompt: str | None = None) -> TranscriptResult:
        audio_bytes = wav_path.read_bytes()
        instruction = _DEFAULT_GEMINI_INSTRUCTIONS
        if prompt and prompt.strip():
            instruction = f"{instruction}\n\nAirspace context: {prompt.strip()}"

        t0 = time.perf_counter()
        response = self._client.models.generate_content(
            model=self.model_id,
            contents=[
                instruction,
                self._types.Part.from_bytes(data=audio_bytes, mime_type="audio/wav"),
            ],
            config=self._types.GenerateContentConfig(temperature=0.0),
        )
        latency = time.perf_counter() - t0
        text = (response.text or "").strip()

        return TranscriptResult(
            text=text,
            avg_logprob=None,
            no_speech_prob=None,
            compression_ratio=None,
            latency_sec=round(latency, 3),
            backend=self.backend_name,
            model_id=self.model_id,
        )
