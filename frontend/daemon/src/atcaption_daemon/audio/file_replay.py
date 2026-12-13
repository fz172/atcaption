"""``FileReplaySource`` — plays WAV files through the pipeline as if streamed.

REQUIREMENTS §7.3 (the dev/test implementation of the audio seam) and §11.2
(harness pacing). Emits uniform 16 kHz mono s16le frames at:

* ``pacing=None`` (or ``0``) — as fast as the machine allows (batch regression)
* ``pacing=1.0`` — 1× wall-clock (default): gate timing, hangover, and
  per-utterance latency behave exactly as in production
* ``pacing=n`` — n× real time

Multiple files concatenate into one continuous stream (simulating a "flight
session"); ``gap_s`` optionally inserts pads between files and ``pad_sec``
pads at the head and tail, so the energy gate's open/close transitions can
be exercised around real speech (§11.2 "gate exercise"). Pads are silence by
default or white noise at ``pad_noise_amp`` (normalized 0..1) — a fixed
``seed`` keeps noise pads reproducible.
"""

from __future__ import annotations

import array
import random
import sys
import time
from pathlib import Path
from typing import Iterator, Sequence

from atcaption_daemon.audio.base import FRAME_BYTES, FRAME_SAMPLES, SAMPLE_RATE, SAMPLE_WIDTH, AudioSource
from atcaption_daemon.audio.wav_io import load_pcm16k_mono


class FileReplaySource(AudioSource):
    def __init__(
        self,
        paths: str | Path | Sequence[str | Path],
        *,
        pacing: float | None = 1.0,
        frame_bytes: int = FRAME_BYTES,
        gap_s: float = 0.0,
        pad_sec: float = 0.0,
        pad_noise_amp: float | None = None,
        seed: int = 0,
    ) -> None:
        if isinstance(paths, (str, Path)):
            paths = [paths]
        self.paths = [Path(p) for p in paths]
        if not self.paths:
            raise ValueError("FileReplaySource needs at least one WAV path")
        if frame_bytes <= 0 or frame_bytes % 2:
            raise ValueError("frame_bytes must be a positive even number")
        if pacing is not None and pacing < 0:
            raise ValueError("pacing must be None (fast), 0 (fast), or > 0")
        if gap_s < 0 or pad_sec < 0:
            raise ValueError("gap_s and pad_sec must be >= 0")
        if pad_noise_amp is not None and not 0.0 <= pad_noise_amp <= 1.0:
            raise ValueError(f"pad_noise_amp must be in [0, 1], got {pad_noise_amp}")
        missing = [str(p) for p in self.paths if not p.is_file()]
        if missing:
            raise FileNotFoundError(f"WAV file(s) not found: {', '.join(missing)}")
        self.pacing = pacing
        self.frame_bytes = frame_bytes
        self.gap_s = max(0.0, gap_s)
        self.pad_sec = max(0.0, pad_sec)
        self.pad_noise_amp = pad_noise_amp
        self.seed = int(seed)
        self._pcm: bytes | None = None

    # -- lifecycle ------------------------------------------------------------

    def open(self) -> None:
        """Ingest + convert all files now (fail fast on bad WAVs). Idempotent."""
        if self._pcm is not None:
            return
        chunks = [load_pcm16k_mono(p) for p in self.paths]
        if self.gap_s > 0 and len(chunks) > 1:
            gap = self._make_pad(self.gap_s, frame_align=False)
            merged: list[bytes] = []
            for i, c in enumerate(chunks):
                if i:
                    merged.append(gap)
                merged.append(c)
            chunks = merged
        if self.pad_sec > 0:
            pad = self._make_pad(self.pad_sec)
            chunks = [pad, *chunks, pad]
        self._pcm = b"".join(chunks)

    def close(self) -> None:
        self._pcm = None  # drop the buffer; re-open reloads from disk

    # -- pads ---------------------------------------------------------------------

    def _make_pad(self, sec: float, *, frame_align: bool = True) -> bytes:
        """Silence or seeded white noise.

        Head/tail pads are frame-aligned (whole 30 ms frames — keeps the
        gate's frame math tidy around stream edges); inter-file gaps use the
        exact sample count (the original ``gap_s`` contract).
        """
        if frame_align:
            n_samples = max(0, round(sec * SAMPLE_RATE / FRAME_SAMPLES)) * FRAME_SAMPLES
        else:
            n_samples = max(0, round(sec * SAMPLE_RATE))
        if self.pad_noise_amp is None:
            return bytes(n_samples * SAMPLE_WIDTH)
        rng = random.Random(self.seed)
        a = array.array(
            "h",
            [int(rng.uniform(-1.0, 1.0) * self.pad_noise_amp * 32767) for _ in range(n_samples)],
        )
        if sys.byteorder != "little":
            a.byteswap()
        return a.tobytes()

    # -- streaming ------------------------------------------------------------

    def frames(self) -> Iterator[bytes]:
        if self._pcm is None:
            self.open()
        assert self._pcm is not None
        pcm = self._pcm
        bytes_per_sec = SAMPLE_RATE * SAMPLE_WIDTH
        next_due = time.monotonic()
        for off in range(0, len(pcm), self.frame_bytes):
            chunk = pcm[off : off + self.frame_bytes]
            yield chunk
            if self.pacing:  # None/0 → fast, no sleeping
                frame_dt = (len(chunk) / bytes_per_sec) / self.pacing
                now = time.monotonic()
                if now - next_due > max(0.25, frame_dt * 4):
                    # Consumer paused (e.g. pause/resume); re-anchor clock instead
                    # of fast-forwarding the entire paused gap.
                    next_due = now
                next_due += frame_dt
                delay = next_due - now
                if delay > 0:
                    time.sleep(delay)

    # -- introspection ----------------------------------------------------------

    @property
    def total_duration_sec(self) -> float:
        if self._pcm is None:
            self.open()
        assert self._pcm is not None
        return len(self._pcm) / (SAMPLE_RATE * SAMPLE_WIDTH)

    def describe(self) -> str:
        pacing = "fast" if not self.pacing else f"{self.pacing}x"
        files = ", ".join(p.name for p in self.paths)
        return f"FileReplaySource[{files}] pacing={pacing}"
