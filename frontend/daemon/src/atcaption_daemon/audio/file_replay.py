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
import math
import random
import sys
import time
import wave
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
        loop: bool = False,
        loop_gap_s: float = 1.5,
    ) -> None:
        if isinstance(paths, (str, Path)):
            paths = [paths]
        self.paths = [Path(p) for p in paths]
        if not self.paths:
            raise ValueError("FileReplaySource needs at least one WAV path")
        if frame_bytes <= 0 or frame_bytes % 2:
            raise ValueError("frame_bytes must be a positive even number")
        if pacing is not None and (not math.isfinite(pacing) or pacing < 0):
            raise ValueError("pacing must be None (fast), 0 (fast), or > 0")
        if not math.isfinite(gap_s) or not math.isfinite(pad_sec) or gap_s < 0 or pad_sec < 0:
            raise ValueError("gap_s and pad_sec must be finite and >= 0")
        if not math.isfinite(loop_gap_s) or loop_gap_s < 0:
            raise ValueError("loop_gap_s must be finite and >= 0")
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
        self.loop = bool(loop)
        self.loop_gap_s = max(0.0, float(loop_gap_s))
        self._opened = False
        self._total_bytes: int | None = None
        self._pad: bytes = b""
        self._gap: bytes = b""
        self._loop_gap: bytes = b""

    # -- lifecycle ------------------------------------------------------------

    def open(self) -> None:
        """Validate WAV headers and precompute stream duration (no full-corpus RAM load)."""
        if self._opened:
            return
        total_bytes = 0
        for p in self.paths:
            with wave.open(str(p), "rb") as w:
                comptype = w.getcomptype()
                if comptype != "NONE":
                    raise ValueError(f"{p}: compressed WAV ({comptype}) not supported — PCM only")
                sampwidth = w.getsampwidth()
                if sampwidth not in (1, 2, 3, 4):
                    raise ValueError(f"unsupported PCM sample width: {sampwidth}")
                n_channels = w.getnchannels()
                rate = w.getframerate()
                if n_channels <= 0 or rate <= 0:
                    raise ValueError(f"{p}: invalid WAV channel/rate ({n_channels} ch, {rate} Hz)")
                n_frames = w.getnframes()
            if rate == SAMPLE_RATE:
                n_out = n_frames
            else:
                n_out = max(0, round(n_frames / (rate / SAMPLE_RATE))) if n_frames else 0
            total_bytes += n_out * SAMPLE_WIDTH

        self._gap = self._make_pad(self.gap_s, frame_align=False) if (self.gap_s > 0 and len(self.paths) > 1) else b""
        self._pad = self._make_pad(self.pad_sec) if self.pad_sec > 0 else b""
        self._loop_gap = self._make_pad(self.loop_gap_s) if (self.loop and self.loop_gap_s > 0) else b""

        total_bytes += len(self._gap) * max(0, len(self.paths) - 1) + 2 * len(self._pad)
        self._total_bytes = total_bytes
        self._opened = True

    def close(self) -> None:
        self._opened = False
        self._total_bytes = None
        self._pad = b""
        self._gap = b""
        self._loop_gap = b""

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

    def _iter_pass_chunks(self) -> Iterator[bytes]:
        """Yield PCM chunks for one pass (head pad, files+gaps, tail pad)."""
        if self._pad:
            yield self._pad
        for i, path in enumerate(self.paths):
            if i and self._gap:
                yield self._gap
            yield load_pcm16k_mono(path)
        if self._pad:
            yield self._pad

    def frames(self) -> Iterator[bytes]:
        if not self._opened:
            self.open()
        bytes_per_sec = SAMPLE_RATE * SAMPLE_WIDTH
        next_due = time.monotonic()
        buf = bytearray()
        buf_off = 0
        skip_bytes = 0
        pass_bytes = (self._total_bytes or 0) + len(self._loop_gap)
        first_pass = True

        def _pace(chunk_len: int) -> None:
            nonlocal next_due, skip_bytes
            if not self.pacing:  # None/0 → fast, no sleeping
                return
            frame_dt = (chunk_len / bytes_per_sec) / self.pacing
            now = time.monotonic()
            next_due += frame_dt
            lag = now - next_due
            if lag > max(0.25, frame_dt * 4):
                # Consumer paused (e.g. pause/resume); advance the replay cursor
                # so resumed transcription stays aligned with real-time audio.
                skip_frames = int(lag * self.pacing * bytes_per_sec) // self.frame_bytes
                if skip_frames > 0:
                    delta_bytes = skip_frames * self.frame_bytes
                    skip_bytes += delta_bytes
                    next_due += (delta_bytes / bytes_per_sec) / self.pacing
                else:
                    next_due = now
                return
            delay = next_due - now
            if delay > 0:
                time.sleep(delay)

        while self._opened:
            if not first_pass:
                if self.loop and skip_bytes > 0 and pass_bytes > 0:
                    skip_bytes %= pass_bytes
                    skip_bytes -= skip_bytes % SAMPLE_WIDTH
                if self._loop_gap:
                    buf.extend(self._loop_gap)
            first_pass = False
            for seg in self._iter_pass_chunks():
                if not self._opened:
                    return
                if not seg:
                    continue
                buf.extend(seg)
                avail = len(buf) - buf_off
                if skip_bytes > 0 and avail > 0:
                    drop = min(avail, skip_bytes)
                    drop -= drop % SAMPLE_WIDTH
                    if drop > 0:
                        buf_off += drop
                        skip_bytes -= drop
                        avail -= drop
                    if buf_off >= len(buf):
                        buf.clear()
                        buf_off = 0
                        continue
                    elif buf_off >= 65_536:
                        del buf[:buf_off]
                        buf_off = 0
                if avail >= self.frame_bytes:
                    n_frames = avail // self.frame_bytes
                    with memoryview(buf) as mv:
                        batch = [
                            bytes(
                                mv[buf_off + i * self.frame_bytes : buf_off + (i + 1) * self.frame_bytes]
                            )
                            for i in range(n_frames)
                        ]
                    buf_off += n_frames * self.frame_bytes
                    if buf_off >= len(buf):
                        buf.clear()
                        buf_off = 0
                    elif buf_off >= 65_536:
                        del buf[:buf_off]
                        buf_off = 0
                    idx = 0
                    while idx < len(batch) and self._opened:
                        if skip_bytes >= self.frame_bytes:
                            skip_n = min(len(batch) - idx, skip_bytes // self.frame_bytes)
                            skip_bytes -= skip_n * self.frame_bytes
                            idx += skip_n
                            continue
                        frame = batch[idx]
                        idx += 1
                        yield frame
                        _pace(len(frame))
            if not self.loop:
                break

        rem = len(buf) - buf_off
        if rem > 0 and self._opened:
            if skip_bytes > 0:
                if skip_bytes >= rem:
                    return
                buf_off += skip_bytes - (skip_bytes % SAMPLE_WIDTH)
            tail = bytes(buf[buf_off:])
            if tail:
                yield tail
                _pace(len(tail))

    # -- introspection ----------------------------------------------------------

    @property
    def total_duration_sec(self) -> float:
        if not self._opened:
            self.open()
        assert self._total_bytes is not None
        return self._total_bytes / (SAMPLE_RATE * SAMPLE_WIDTH)

    def describe(self) -> str:
        pacing = "fast" if not self.pacing else f"{self.pacing}x"
        files = ", ".join(p.name for p in self.paths)
        return f"FileReplaySource[{files}] pacing={pacing}"
