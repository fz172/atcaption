"""CrispASR (GGUF) backend — ggml runtime for Cohere Transcribe 2 / Nano and friends.

CrispASR (https://github.com/CrispStrobe/CrispASR) is a C++/ggml inference
runtime with prebuilt binaries for macOS (Metal), Linux x86_64 (CPU/CUDA/
Vulkan/HIP) and Linux ARM64 (CPU) — the deployment path for edge boxes such
as the Raspberry Pi 5 and Jetson (CPU). It needs no Python beyond the stdlib,
so this backend works in any environment, including the lean ones used for
Cohere (transformers 5.x) benchmarks.

Setup:
    # binary (pick the asset for your platform)
    curl -L -o crispasr.tar.gz https://github.com/CrispStrobe/CrispASR/releases/download/v0.8.58/crispasr-macos-arm64.tar.gz
    tar xzf crispasr.tar.gz   # -> crispasr binary

    # weights (Cohere Transcribe 2 Nano GGUF, Apache 2.0)
    hf download cstr/cohere-transcribe-2.0-nano-GGUF cohere-transcribe-2-nano-q8_0.gguf

The binary is located via the ``binary`` argument, the ``CRISPASR_BIN``
environment variable, ``crispasr`` on PATH, or the repo-convention vendored
path ``models/crispasr/crispasr``. ``model`` must be a local .gguf file
(e.g. the 2B GGUFs in ``cstr/cohere-transcribe-2.0-GGUF``).

Cohere Transcribe 2 (``cohere_v2`` backend) specifics:
- ``transcript_mode`` verbatim/clean maps to ``--transcript-mode``.
- No free-form prompts; the domain-conditioning lever is *hotwords*
  (``--hotwords`` / ``--hotwords-file``), an Aho-Corasick logit bias applied
  during greedy decoding. Hotwords are UNBIASED under beam search, so use
  ``beam_size <= 1`` (greedy) when hotwords matter. Greedy is also the
  runtime's recommended default for this model (beam buys ~0.04 pp WER at
  2.1-2.5x the time).
- Language is set explicitly (``-l en``): automatic LID degrades on clips
  shorter than ~4 s, which is most ATC traffic.
- Do NOT put VAD in front of Transcribe 2: measured to worsen WER and halve
  speed; the model chunks >35 s audio itself.

``latency_sec`` is the runtime's internal transcription time (parsed from
its "transcribed Xs audio in Ys" log line), i.e. inference-only and
comparable to the other backends; per-clip process startup and model load
are excluded.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
import time
from collections.abc import Sequence
from pathlib import Path

from atcaption.transcribers.base import TranscriptResult, Transcriber
from atcaption.transcribers.degeneration import audio_duration_sec, guard_transcript

_TIMING_RE = re.compile(r"transcribed\s+[\d.]+s audio in\s+([\d.]+)s")


def _hotword_phrases(path: Path) -> list[str]:
    """Read a hotword vocabulary file into clean bias phrases.

    The CrispASR runtime treats **every non-empty line** of ``--hotwords-file``
    as a bias phrase — including ``#`` comment lines, whose token fragments
    enter the trie and measurably flip borderline clips (verified 2026-12-17:
    the raw config headers changed one KPAO decode vs. the comment-stripped
    set). Comments and blank lines are therefore stripped here so every
    client — product CLI, eval, draft pipeline, Pi daemon — sends the
    identical clean phrase set. Phrase order and duplicates are preserved
    (a phrase duplicated across files intentionally double-boosts).
    """
    phrases: list[str] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        phrases.append(s)
    return phrases


class CrispAsrTranscriber(Transcriber):
    """Offline CrispASR transcriber driving the ``crispasr`` CLI against a GGUF model."""

    backend_name = "crispasr"

    def __init__(
        self,
        model: str,
        binary: str | None = None,
        language: str = "en",
        beam_size: int = 1,
        transcript_mode: str = "verbatim",
        hotwords: str | None = None,
        hotwords_file: Path | None = None,
        hotwords_files: Sequence[Path] | None = None,
        hotwords_boost: float | None = None,
        threads: int | None = None,
    ) -> None:
        cli_bin = binary or os.environ.get("CRISPASR_BIN") or shutil.which("crispasr")
        if not cli_bin:
            # Repo-convention fallback: vendored binary under models/crispasr/
            vendored = Path("models") / "crispasr" / "crispasr"
            if vendored.exists():
                cli_bin = str(vendored)
        if not cli_bin or not Path(cli_bin).exists():
            raise FileNotFoundError(
                "crispasr binary not found. Pass binary=..., set CRISPASR_BIN, or put "
                "crispasr on PATH (see https://github.com/CrispStrobe/CrispASR#releases)."
            )
        model_path = Path(model)
        if not model_path.exists():
            raise FileNotFoundError(f"GGUF model file not found: {model_path}")
        if model_path.suffix.lower() != ".gguf":
            print(f"Warning: '{model_path}' does not have a .gguf extension; "
                  "CrispASR backend selection may fall back to filename heuristics.")

        if beam_size > 1:
            print(f"Note: CrispASR beam search (-bs {beam_size}) is ~2x+ slower for "
                  "Cohere Transcribe 2 for ~0 WER gain, and hotword biasing is disabled "
                  "under beam search. Greedy (--beam-size 1) is the recommended default.")
        hotwords_file_list: list[Path] = []
        if hotwords_files:
            hotwords_file_list = [Path(p) for p in hotwords_files]
        elif hotwords_file:
            hotwords_file_list = [Path(hotwords_file)]
        for p in hotwords_file_list:
            if not p.exists():
                raise FileNotFoundError(f"Hotwords file not found: {p}")

        if (hotwords or hotwords_file_list) and beam_size > 1:
            print("Warning: hotwords are ignored by the runtime under beam search; "
                  "use --beam-size 1 for hotword biasing.")

        self._cli_bin = str(cli_bin)
        self.model_id = str(model_path)
        self.language = language
        self.beam_size = beam_size
        self.transcript_mode = transcript_mode
        self.hotwords = hotwords
        self._hotwords_files = hotwords_file_list
        self.hotwords_boost = hotwords_boost
        self.threads = threads

    def transcribe(self, wav_path: Path, prompt: str | None = None) -> TranscriptResult:
        # cohere_v2 has no free-form prompt conditioning; domain biasing goes
        # through hotwords instead, so `prompt` is intentionally ignored.
        with tempfile.TemporaryDirectory(prefix="atcaption_crispasr_") as tmpdir:
            out_base = Path(tmpdir) / "out"
            cmd = [
                self._cli_bin,
                "-m", self.model_id,
                "-f", str(wav_path),
                "-l", self.language,
                "--transcript-mode", self.transcript_mode,
                "-otxt",
                "-of", str(out_base),
            ]
            if self.beam_size > 1:
                cmd.extend(["-bs", str(self.beam_size)])
            if self.threads:
                cmd.extend(["-t", str(self.threads)])
            if self.hotwords:
                if isinstance(self.hotwords, str):
                    hw = self.hotwords
                else:
                    hw = ",".join(h.strip() for h in self.hotwords if h and h.strip())
                if hw:
                    cmd.extend(["--hotwords", hw])
            if self._hotwords_files:
                # Normalize every vocabulary into one comment-free combined file:
                # the runtime biases on every non-empty line it receives, so '#'
                # comment headers must never reach it (see _hotword_phrases).
                # Multiple vocabularies (e.g. generic ATC base + location-derived
                # airport overlay) are concatenated in file order.
                phrases: list[str] = []
                for p in self._hotwords_files:
                    phrases.extend(_hotword_phrases(p))
                combined = Path(tmpdir) / "hotwords_combined.txt"
                combined.write_text("\n".join(phrases) + ("\n" if phrases else ""), encoding="utf-8")
                cmd.extend(["--hotwords-file", str(combined)])
            if self.hotwords_boost is not None:
                cmd.extend(["--hotwords-boost", str(self.hotwords_boost)])

            t0 = time.perf_counter()
            proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
            wall = time.perf_counter() - t0

            if proc.returncode != 0:
                raise RuntimeError(
                    f"crispasr failed ({proc.returncode}): {(proc.stderr or proc.stdout).strip()[-500:]}"
                )

            txt_path = out_base.with_suffix(".txt")
            if not txt_path.exists():
                raise RuntimeError(f"crispasr produced no transcript file for {wav_path}")
            text = txt_path.read_text(encoding="utf-8").strip()

            # Degeneration guard: greedy + hotword-biased decoding can fall
            # into repetition loops that no runtime flag stops (measured:
            # --frequency-penalty 0-4, --max-len, --no-fallback all inert).
            # Truncate the loop, keep the legitimate prefix.
            text, truncated = guard_transcript(
                text, duration_sec=audio_duration_sec(wav_path)
            )
            if truncated:
                print(f"Warning: truncated degenerate repetition in transcript for "
                      f"{Path(wav_path).name}")

            # Inference-only latency from the runtime's own timing line;
            # fall back to wall time if the format ever changes.
            match = _TIMING_RE.search(proc.stdout + "\n" + proc.stderr)
            latency = float(match.group(1)) if match else wall

        return TranscriptResult(
            text=text,
            avg_logprob=None,
            no_speech_prob=None,
            compression_ratio=None,
            latency_sec=round(latency, 3),
            backend=self.backend_name,
            model_id=self.model_id,
            degeneration_truncated=truncated,
        )
