"""Cohere Transcribe 2 backend via Hugging Face Transformers.

Requires a transformers build with ``cohere_asr_v2`` support (the 450M Nano
and 2B models; not available in transformers 4.57.x — use a 5.x release or
main). FastConformer encoder + GQA decoder seq2seq; audio longer than 35 s is
auto-split at quiet points and rejoined via ``audio_chunk_index``. Cohere
Transcribe 2 accepts no free-form prompts or custom vocabulary lists, so the
``prompt`` argument is accepted for interface compatibility but ignored.
Language is set explicitly (Cohere recommends this for clips < 4 s).
"""

from __future__ import annotations

import time
from pathlib import Path

import torch

from atcaption.transcribers.base import TranscriptResult, Transcriber


class CohereTranscribeTranscriber(Transcriber):
    """Offline Cohere Transcribe 2 transcriber (e.g. cohere-transcribe-2.0-nano)."""

    backend_name = "cohere-transcribe"

    def __init__(
        self,
        model: str,
        device: str = "cpu",
        beam_size: int = 5,
        language: str = "en",
        transcript_mode: str = "verbatim",
    ) -> None:
        from transformers import AutoModelForSpeechSeq2Seq, AutoProcessor

        self.model_id = model
        self.beam_size = beam_size
        self.language = language
        self.transcript_mode = transcript_mode
        dtype = torch.float16 if device == "cuda" else torch.float32
        print(f"Loading Cohere Transcribe model '{model}' (device={device}, dtype={dtype})...")
        self._processor = AutoProcessor.from_pretrained(model)
        self._model = AutoModelForSpeechSeq2Seq.from_pretrained(model, dtype=dtype)
        self._model.to(device)
        self._model.eval()
        self._device = torch.device(device)

    def transcribe(self, wav_path: Path, prompt: str | None = None) -> TranscriptResult:
        # Cohere Transcribe 2 has no free-form prompt / custom-vocab conditioning.
        t0 = time.perf_counter()
        inputs = self._processor.apply_transcription_request(
            str(wav_path), language=self.language, transcript_mode=self.transcript_mode
        ).to(self._device, dtype=self._model.dtype)
        with torch.no_grad():
            outputs = self._model.generate(**inputs, num_beams=self.beam_size)
        latency = time.perf_counter() - t0

        text = self._processor.decode(
            outputs,
            skip_special_tokens=True,
            audio_chunk_index=inputs["audio_chunk_index"],
        )[0].strip()
        return TranscriptResult(
            text=text,
            avg_logprob=None,
            no_speech_prob=None,
            compression_ratio=None,
            latency_sec=round(latency, 3),
            backend=self.backend_name,
            model_id=self.model_id,
        )
