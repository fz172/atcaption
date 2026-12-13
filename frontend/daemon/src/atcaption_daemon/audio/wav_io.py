"""WAV ingest: read WAV files into the pipeline frame format (16 kHz mono s16le).

REQUIREMENTS §7.3/§11.2: the file-replay source accepts "WAV files (16 kHz
mono preferred; other formats resampled at ingest)". Pure stdlib (``wave``,
``array``) — the daemon stays dependency-light (§12.4/B10).

Supported inputs: uncompressed PCM WAV, 8/16/24/32-bit, any sample rate,
any channel count (downmixed to mono by averaging). Conversion is linear
interpolation — fine for harness/test material; production capture is natively
16 kHz mono (§5) and never passes through here.
"""

from __future__ import annotations

import array
import sys
from pathlib import Path

from atcaption_daemon.audio.base import CHANNELS, SAMPLE_RATE

_S16_MIN = -32768
_S16_MAX = 32767


def _decode_pcm(raw: bytes, sampwidth: int) -> list[int]:
    """Decode raw little-endian PCM bytes to signed ints at native width."""
    if sampwidth == 1:  # 8-bit WAV is unsigned
        return [b - 128 for b in raw]
    if sampwidth == 2:
        a = array.array("h")
        a.frombytes(raw[: len(raw) - len(raw) % 2])
        if sys.byteorder != "little":
            a.byteswap()
        return list(a)
    if sampwidth == 3:
        return [
            int.from_bytes(raw[i : i + 3], "little", signed=True) for i in range(0, len(raw) - 2, 3)
        ]
    if sampwidth == 4:
        a = array.array("i")
        a.frombytes(raw[: len(raw) - len(raw) % 4])
        if sys.byteorder != "little":
            a.byteswap()
        return list(a)
    raise ValueError(f"unsupported PCM sample width: {sampwidth}")


def _to_mono(samples: list[int], n_channels: int) -> list[int]:
    if n_channels <= 1:
        return samples
    n_frames = len(samples) // n_channels
    return [sum(samples[i * n_channels : (i + 1) * n_channels]) // n_channels for i in range(n_frames)]


def _to_s16(samples: list[int], sampwidth: int) -> list[int]:
    """Scale native-width samples into the s16 range (8/24/32-bit inputs)."""
    if sampwidth == 2:
        return [max(_S16_MIN, min(_S16_MAX, s)) for s in samples]
    max_val = float(2 ** (8 * sampwidth - 1) - 1)
    scale = _S16_MAX / max_val
    return [max(_S16_MIN, min(_S16_MAX, round(s * scale))) for s in samples]


def read_wav(path: str | Path) -> tuple[list[int], int, int]:
    """Read a WAV file → ``(mono samples at native width, sample rate, sampwidth)``.

    Raises ``ValueError`` for non-PCM (compressed) WAVs.
    """
    import wave

    p = Path(path)
    with wave.open(str(p), "rb") as w:
        n_channels = w.getnchannels()
        sampwidth = w.getsampwidth()
        rate = w.getframerate()
        comptype = w.getcomptype()
        raw = w.readframes(w.getnframes())
    if comptype != "NONE":
        raise ValueError(f"{p}: compressed WAV ({comptype}) not supported — PCM only")
    samples = _decode_pcm(raw, sampwidth)
    samples = _to_mono(samples, n_channels)
    return samples, rate, sampwidth


def resample_linear(samples: list[int], src_rate: int, dst_rate: int) -> list[int]:
    """Linear-interpolation resampler (pure Python; ingest-time only)."""
    if src_rate == dst_rate or not samples:
        return list(samples)
    ratio = src_rate / dst_rate
    n_out = max(0, round(len(samples) / ratio))
    last = len(samples) - 1
    out = [0] * n_out
    for i in range(n_out):
        pos = i * ratio
        i0 = int(pos)
        if i0 >= last:
            out[i] = samples[last]
            continue
        frac = pos - i0
        s0, s1 = samples[i0], samples[i0 + 1]
        out[i] = round(s0 + (s1 - s0) * frac)
    return out


def load_pcm16k_mono(path: str | Path) -> bytes:
    """Load any supported WAV → s16le 16 kHz mono PCM bytes (the frame format)."""
    import wave

    p = Path(path)
    with wave.open(str(p), "rb") as w:
        n_channels = w.getnchannels()
        sampwidth = w.getsampwidth()
        rate = w.getframerate()
        comptype = w.getcomptype()
        raw = w.readframes(w.getnframes())
    if comptype != "NONE":
        raise ValueError(f"{p}: compressed WAV ({comptype}) not supported — PCM only")
    # Fast path: already 16 kHz mono s16le PCM → zero Python sample-list roundtrip.
    if rate == SAMPLE_RATE and n_channels == CHANNELS and sampwidth == 2:
        return raw[: len(raw) - (len(raw) % 2)]

    samples = _decode_pcm(raw, sampwidth)
    samples = _to_mono(samples, n_channels)
    samples = resample_linear(samples, rate, SAMPLE_RATE)
    samples = _to_s16(samples, sampwidth)
    a = array.array("h")
    a.extend(samples)
    if sys.byteorder != "little":
        a.byteswap()
    return a.tobytes()


def write_test_wav(
    path: str | Path,
    samples: list[int],
    rate: int = SAMPLE_RATE,
    n_channels: int = CHANNELS,
    sampwidth: int = 2,
) -> Path:
    """Write a PCM WAV (test helper; interleaves mono samples when n_channels > 1)."""
    import wave

    p = Path(path)
    if n_channels > 1:
        interleaved: list[int] = []
        for s in samples:
            interleaved.extend([s] * n_channels)
        samples = interleaved
    if sampwidth == 1:
        raw = bytes((max(0, min(255, s + 128))) for s in samples)
    elif sampwidth == 2:
        a = array.array("h")
        a.extend(max(_S16_MIN, min(_S16_MAX, s)) for s in samples)
        if sys.byteorder != "little":
            a.byteswap()
        raw = a.tobytes()
    elif sampwidth == 3:
        raw = b"".join(
            (max(-(2**23), min(2**23 - 1, s)).to_bytes(3, "little", signed=True) for s in samples)
        )
    elif sampwidth == 4:
        a = array.array("i")
        a.extend(max(-(2**31), min(2**31 - 1, s)) for s in samples)
        if sys.byteorder != "little":
            a.byteswap()
        raw = a.tobytes()
    else:
        raise ValueError(f"unsupported sampwidth {sampwidth}")
    with wave.open(str(p), "wb") as w:
        w.setnchannels(n_channels)
        w.setsampwidth(sampwidth)
        w.setframerate(rate)
        w.writeframes(raw)
    return p


def sine_samples(duration_sec: float, rate: int = SAMPLE_RATE, freq: float = 1000.0, amp: float = 0.5) -> list[int]:
    """Helper: signed 16-bit sine at ``amp`` full-scale."""
    import math

    n = int(round(duration_sec * rate))
    peak = int(32767 * amp)
    return [int(peak * math.sin(2 * math.pi * freq * i / rate)) for i in range(n)]
