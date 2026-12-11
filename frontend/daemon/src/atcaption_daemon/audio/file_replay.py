"""``FileReplaySource`` — plays WAV files through the pipeline as if streamed.

REQUIREMENTS §7.3 (the dev/test implementation of the audio seam) and §11.2
(harness pacing). Emits uniform 16 kHz mono s16le frames at:

* ``pacing=None`` (or ``0``) — as fast as the machine allows (batch regression)
* ``pacing=1.0`` — 1× wall-clock (default): gate timing, hangover, and
  per-utterance latency behave exactly as in production
* ``pacing=n`` — n× real time

Multiple files concatenate into one continuous stream (simulating a "flight
session"); ``gap_s`` optionally inserts silence between files so the energy
gate can be exercised on open/close transitions.
"""

from __future__ import annotations

import time
from pathlib import Path
from typing import Iterator, Sequence

from atcaption_daemon.audio.base import FRAME_BYTES, SAMPLE_RATE, SAMPLE_WIDTH, AudioSource
from atcaption_daemon.audio.wav_io import load_pcm16k_mono


class FileReplaySource(AudioSource):
    def __init__(
        self,
        paths: str | Path | Sequence[str | Path],
        *,
        pacing: float | None = 1.0,
        frame_bytes: int = FRAME_BYTES,
        gap_s: float = 0.0,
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
        missing = [str(p) for p in self.paths if not p.is_file()]
        if missing:
            raise FileNotFoundError(f"WAV file(s) not found: {', '.join(missing)}")
        self.pacing = pacing
        self.frame_bytes = frame_bytes
        self.gap_s = max(0.0, gap_s)
        self._pcm: bytes | None = None

    # -- lifecycle ------------------------------------------------------------

    def open(self) -> None:
        """Ingest + convert all files now (fail fast on bad WAVs). Idempotent."""
        if self._pcm is not None:
            return
        chunks = [load_pcm16k_mono(p) for p in self.paths]
        if self.gap_s > 0 and len(chunks) > 1:
            silence = bytes(int(SAMPLE_RATE * self.gap_s) * SAMPLE_WIDTH)
            merged: list[bytes] = []
            for i, c in enumerate(chunks):
                if i:
                    merged.append(silence)
                merged.append(c)
            chunks = merged
        self._pcm = b"".join(chunks)

    def close(self) -> None:
        self._pcm = None  # drop the buffer; re-open reloads from disk

    # -- streaming ------------------------------------------------------------

    def frames(self) -> Iterator[bytes]:
        if self._pcm is None:
            self.open()
        assert self._pcm is not None
        pcm = self._pcm
        bytes_per_sec = SAMPLE_RATE * SAMPLE_WIDTH
        start = time.monotonic()
        for off in range(0, len(pcm), self.frame_bytes):
            yield pcm[off : off + self.frame_bytes]
            if self.pacing:  # None/0 → fast, no sleeping
                target = start + (off / bytes_per_sec) / self.pacing
                delay = target - time.monotonic()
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
