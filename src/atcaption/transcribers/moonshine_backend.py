"""Moonshine (Useful Sensors) edge-ASR backend via Hugging Face Transformers.

Moonshine is a Whisper-style seq2seq model with a custom tokenizer that
processes audio at native length (no 30 s zero-padding), which makes it
substantially faster than Whisper on short clips. Requires transformers
with ``MoonshineForConditionalGeneration`` (>= 4.48). Moonshine has no
initial-prompt conditioning: the ``prompt`` argument is accepted for
interface compatibility but ignored.
"""

from __future__ import annotations

import time
from pathlib import Path

import soundfile as sf
import torch

from atcaption.transcribers.base import TranscriptResult, Transcriber


class MoonshineTranscriber(Transcriber):
    """Offline Moonshine transcriber for an HF repo ID or local directory."""

    backend_name = "moonshine"

    def __init__(self, model: str, device: str = "cpu", beam_size: int = 5) -> None:
        from transformers import AutoProcessor, MoonshineForConditionalGeneration

        self.model_id = model
        self.beam_size = beam_size
        dtype = torch.float16 if device == "cuda" else torch.float32
        print(f"Loading Moonshine model '{model}' (device={device}, dtype={dtype})...")
        self._processor = AutoProcessor.from_pretrained(model)
        self._model = MoonshineForConditionalGeneration.from_pretrained(model, dtype=dtype)
        self._model.to(device)
        self._model.eval()
        self._device = torch.device(device)

    def transcribe(self, wav_path: Path, prompt: str | None = None) -> TranscriptResult:
        # Moonshine has no prompt conditioning; `prompt` is intentionally ignored.
        audio, sr = sf.read(wav_path, dtype="float32")
        if sr != 16000:
            raise ValueError(f"Expected 16 kHz audio for {wav_path}, got {sr} Hz")

        t0 = time.perf_counter()
        inputs = self._processor(audio, sampling_rate=16000, return_tensors="pt").to(self._device)
        with torch.no_grad():
            generated = self._model.generate(
                **inputs, num_beams=self.beam_size, max_new_tokens=225
            )
        latency = time.perf_counter() - t0

        text = self._processor.decode(generated[0], skip_special_tokens=True).strip()
        return TranscriptResult(
            text=text,
            avg_logprob=None,
            no_speech_prob=None,
            compression_ratio=None,
            latency_sec=round(latency, 3),
            backend=self.backend_name,
            model_id=self.model_id,
        )
