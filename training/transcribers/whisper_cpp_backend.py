"""whisper.cpp CLI backend for verifying quantized GGML (.bin) models."""

from __future__ import annotations

import shutil
import subprocess
import time
from pathlib import Path

from atcaption.transcribers.base import TranscriptResult, Transcriber


class WhisperCppTranscriber(Transcriber):
    """Offline whisper.cpp transcriber running whisper-cli against a GGML .bin model."""

    backend_name = "whisper-cpp"

    def __init__(self, model: str, beam_size: int = 5, threads: int = 4) -> None:
        cli_bin = shutil.which("whisper-cli")
        if not cli_bin:
            raise FileNotFoundError(
                "whisper-cli not found in PATH. Install whisper.cpp to use --backend whisper-cpp."
            )
        model_path = Path(model)
        if not model_path.exists():
            raise FileNotFoundError(f"GGML model file not found: {model_path}")

        self._cli_bin = cli_bin
        self.model_id = str(model_path)
        self.beam_size = beam_size
        self.threads = threads

    def transcribe(self, wav_path: Path, prompt: str | None = None) -> TranscriptResult:
        cmd = [
            self._cli_bin,
            "-m",
            self.model_id,
            "-f",
            str(wav_path),
            "-l",
            "en",
            "-nt",
            "-np",
            "-t",
            str(self.threads),
            "-bs",
            str(self.beam_size),
        ]
        if prompt and prompt.strip():
            cmd.extend(["--prompt", prompt.strip()])

        t0 = time.perf_counter()
        proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
        latency = time.perf_counter() - t0

        if proc.returncode != 0:
            raise RuntimeError(f"whisper-cli failed ({proc.returncode}): {proc.stderr.strip()}")

        lines = [line.strip() for line in proc.stdout.splitlines() if line.strip()]
        text = " ".join(lines).strip()

        return TranscriptResult(
            text=text,
            avg_logprob=None,
            no_speech_prob=None,
            compression_ratio=None,
            latency_sec=round(latency, 3),
            backend=self.backend_name,
            model_id=self.model_id,
        )
