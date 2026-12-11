"""Faster-Whisper (CTranslate2) backend with automatic HF-to-CT2 conversion."""

from __future__ import annotations

import shutil
import subprocess
import sys
import time
from pathlib import Path

from faster_whisper import WhisperModel

from atcaption.transcribers.base import TranscriptResult, Transcriber


def _find_ct2_converter() -> str:
    sibling = Path(sys.executable).parent / "ct2-transformers-converter"
    if sibling.exists():
        return str(sibling)
    found = shutil.which("ct2-transformers-converter")
    if found:
        return found
    raise FileNotFoundError(
        "ct2-transformers-converter not found in active environment. "
        "Ensure ctranslate2 and transformers are installed."
    )


def ensure_ct2_model(
    model_ref: str,
    models_dir: Path,
    quantization: str = "int8",
) -> str | Path:
    """Resolve a local CT2 directory, built-in Whisper size, or convert an HF repo ID."""
    candidate = Path(model_ref)
    if candidate.exists() and candidate.is_dir():
        return candidate

    if "/" in model_ref:
        safe_name = model_ref.replace("/", "__")
        cache_dir = models_dir / f"ct2_{safe_name}_{quantization}"
        model_bin = cache_dir / "model.bin"
        if model_bin.exists():
            return cache_dir

        cache_dir.mkdir(parents=True, exist_ok=True)
        converter = _find_ct2_converter()
        cmd = [
            converter,
            "--model",
            model_ref,
            "--output_dir",
            str(cache_dir),
            "--quantization",
            quantization,
            "--copy_files",
            "tokenizer.json",
            "preprocessor_config.json",
            "--force",
        ]
        print(f"Converting Hugging Face model '{model_ref}' to CTranslate2 ({quantization})...")
        print(f"Target cache directory: {cache_dir}")
        proc = subprocess.run(cmd, check=False)
        if proc.returncode != 0 or not model_bin.exists():
            raise RuntimeError(
                f"ct2-transformers-converter failed for '{model_ref}' (exit code {proc.returncode})"
            )
        return cache_dir

    return model_ref


class FasterWhisperTranscriber(Transcriber):
    """Offline CTranslate2 Whisper transcriber supporting HF ATC fine-tunes."""

    backend_name = "faster-whisper"

    def __init__(
        self,
        model: str,
        models_dir: Path = Path("models"),
        device: str = "cpu",
        compute_type: str = "int8",
        beam_size: int = 5,
    ) -> None:
        self.model_id = model
        self.beam_size = beam_size
        resolved = ensure_ct2_model(model, models_dir=models_dir, quantization=compute_type)
        print(f"Loading faster-whisper model from '{resolved}' (device={device}, compute_type={compute_type})...")
        self._model = WhisperModel(str(resolved), device=device, compute_type=compute_type)

    def transcribe(self, wav_path: Path, prompt: str | None = None) -> TranscriptResult:
        t0 = time.perf_counter()
        segments_iter, _ = self._model.transcribe(
            str(wav_path),
            language="en",
            beam_size=self.beam_size,
            vad_filter=False,
            condition_on_previous_text=False,
            initial_prompt=prompt,
        )
        segments = list(segments_iter)
        latency = time.perf_counter() - t0

        text = " ".join(seg.text.strip() for seg in segments if seg.text.strip()).strip()
        if segments:
            avg_logprob = sum(seg.avg_logprob for seg in segments) / len(segments)
            no_speech_prob = max(seg.no_speech_prob for seg in segments)
            compression_ratio = max(seg.compression_ratio for seg in segments)
        else:
            avg_logprob = None
            no_speech_prob = None
            compression_ratio = None

        return TranscriptResult(
            text=text,
            avg_logprob=round(avg_logprob, 4) if avg_logprob is not None else None,
            no_speech_prob=round(no_speech_prob, 4) if no_speech_prob is not None else None,
            compression_ratio=round(compression_ratio, 4) if compression_ratio is not None else None,
            latency_sec=round(latency, 3),
            backend=self.backend_name,
            model_id=self.model_id,
        )
