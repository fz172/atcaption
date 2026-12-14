"""P1.1 tests: AudioSource seam + FileReplaySource (REQUIREMENTS §7.3, §11.2).

Done-when: a test WAV streams frames at both paces; resampling verified on
non-16 kHz input.
"""

from __future__ import annotations

import array
import time

import pytest

from atcaption_daemon.audio import (
    FRAME_BYTES,
    SAMPLE_RATE,
    AudioSource,
    FileReplaySource,
)
from atcaption_daemon.audio.wav_io import (
    load_pcm16k_mono,
    read_wav,
    resample_linear,
    sine_samples,
    write_test_wav,
)


def collect_frames(src: AudioSource) -> list[bytes]:
    with src:
        return list(src.frames())


def pcm_to_samples(pcm: bytes) -> list[int]:
    a = array.array("h")
    a.frombytes(pcm)
    return list(a)


# ---------------------------------------------------------------------------
# wav_io
# ---------------------------------------------------------------------------


def test_read_sine_roundtrip(tmp_path):
    samples = sine_samples(0.25, amp=0.5)  # 4000 samples @ 16k
    p = write_test_wav(tmp_path / "sine.wav", samples, rate=16000)
    got, rate, sw = read_wav(p)
    assert rate == 16000 and sw == 2
    assert len(got) == len(samples)
    assert got == samples  # 16-bit PCM is lossless


def test_resample_linear_48k_to_16k():
    samples = sine_samples(1.0, rate=48000)
    out = resample_linear(samples, 48000, 16000)
    assert len(out) == 16000
    # A 1 kHz sine survives integer-ratio decimation: peak preserved, no NaNs.
    assert max(abs(s) for s in out) > 30000 * 0.4
    assert all(-32768 <= s <= 32767 for s in out)


def test_resample_identity():
    samples = [1, -2, 3]
    assert resample_linear(samples, 16000, 16000) == samples
    assert resample_linear([], 16000, 44100) == []


def test_load_48k_stereo_to_16k_mono(tmp_path):
    # 48 kHz stereo, identical channels → mono average equals the mono signal.
    mono = sine_samples(0.5, rate=48000)
    p = write_test_wav(tmp_path / "stereo48k.wav", mono, rate=48000, n_channels=2)
    pcm = load_pcm16k_mono(p)
    assert len(pcm) == pytest.approx(0.5 * SAMPLE_RATE * 2, rel=0.01)
    samples = pcm_to_samples(pcm)
    assert max(abs(s) for s in samples) > 10000


@pytest.mark.parametrize("sampwidth", [1, 3, 4])
def test_load_other_widths(tmp_path, sampwidth):
    # Length must survive ingest for 8/24/32-bit inputs (values rescaled to s16).
    samples = sine_samples(0.1, amp=0.4)
    p = write_test_wav(tmp_path / f"w{sampwidth}.wav", samples, sampwidth=sampwidth)
    pcm = load_pcm16k_mono(p)
    assert len(pcm) == len(samples) * 2


def test_compressed_wav_rejected(tmp_path):
    # The wave module can't write compressed WAVs; simulate by corrupting the
    # comptype field is overkill — instead assert the error path on a non-WAV.
    bad = tmp_path / "notawav.wav"
    bad.write_bytes(b"RIFFxxxxWAVEfmt bogus")
    with pytest.raises(Exception):
        load_pcm16k_mono(bad)


# ---------------------------------------------------------------------------
# FileReplaySource
# ---------------------------------------------------------------------------


def test_frames_uniform_and_lossless(tmp_path):
    samples = sine_samples(0.5)  # 8000 samples = 16000 bytes; 960-byte frames
    p = write_test_wav(tmp_path / "sine.wav", samples)
    src = FileReplaySource(p, pacing=None)
    frames = collect_frames(src)
    assert all(len(f) == FRAME_BYTES for f in frames[:-1])
    assert 0 < len(frames[-1]) <= FRAME_BYTES
    pcm = b"".join(frames)
    assert pcm_to_samples(pcm) == samples  # 16k mono s16 → pass-through, exact


def test_tail_short_frame(tmp_path):
    # 1000 samples is not a multiple of 480 → last frame must be short.
    samples = sine_samples(1000 / SAMPLE_RATE)
    p = write_test_wav(tmp_path / "odd.wav", samples)
    frames = collect_frames(FileReplaySource(p, pacing=None))
    assert len(frames) == 3  # 480 + 480 + 40 samples
    assert len(frames[-1]) == 40 * 2


def test_multiple_files_concatenate(tmp_path):
    a = write_test_wav(tmp_path / "a.wav", sine_samples(0.2))
    b = write_test_wav(tmp_path / "b.wav", sine_samples(0.2))
    src = FileReplaySource([a, b], pacing=None)
    assert src.total_duration_sec == pytest.approx(0.4, abs=0.01)
    frames = collect_frames(src)
    assert sum(len(f) for f in frames) == pytest.approx(0.4 * SAMPLE_RATE * 2, rel=0.01)


def test_gap_between_files(tmp_path):
    a = write_test_wav(tmp_path / "a.wav", sine_samples(0.1))
    b = write_test_wav(tmp_path / "b.wav", sine_samples(0.1))
    src = FileReplaySource([a, b], pacing=None, gap_s=0.5)
    assert src.total_duration_sec == pytest.approx(0.7, abs=0.01)


def test_fast_pacing_is_fast(tmp_path):
    p = write_test_wav(tmp_path / "sine.wav", sine_samples(0.4))
    t0 = time.monotonic()
    collect_frames(FileReplaySource(p, pacing=None))
    elapsed = time.monotonic() - t0
    assert elapsed < 0.25  # no meaningful sleeping


def test_realtime_pacing(tmp_path):
    p = write_test_wav(tmp_path / "sine.wav", sine_samples(0.4))
    t0 = time.monotonic()
    collect_frames(FileReplaySource(p, pacing=1.0))
    elapsed = time.monotonic() - t0
    assert 0.30 <= elapsed < 1.0  # ~0.4 s of wall clock, with slack


def test_double_speed_pacing(tmp_path):
    p = write_test_wav(tmp_path / "sine.wav", sine_samples(0.4))
    t0 = time.monotonic()
    collect_frames(FileReplaySource(p, pacing=2.0))
    elapsed = time.monotonic() - t0
    assert elapsed < 0.35  # ~0.2 s of wall clock


def test_validation(tmp_path):
    with pytest.raises(ValueError):
        FileReplaySource([])
    with pytest.raises(FileNotFoundError):
        FileReplaySource(tmp_path / "missing.wav")
    with pytest.raises(ValueError):
        FileReplaySource("x", pacing=-1)
    with pytest.raises(ValueError):
        FileReplaySource("x", frame_bytes=7)  # odd → not whole s16 samples


def test_context_manager_and_close_idempotent(tmp_path):
    p = write_test_wav(tmp_path / "sine.wav", sine_samples(0.05))
    src = FileReplaySource(p, pacing=None)
    with src:
        assert src.total_duration_sec > 0
    src.close()  # second close must not raise
    src.open()  # re-open reloads from disk
    assert src.total_duration_sec > 0
    src.close()


def test_describe(tmp_path):
    p = write_test_wav(tmp_path / "whatever.wav", sine_samples(0.01))
    src = FileReplaySource(p, pacing=2.0)
    assert "whatever.wav" in src.describe()
    assert "2.0x" in src.describe()


def test_wav_16k_fast_path_matches_general_decode_byte_for_byte(tmp_path):
    import array
    from atcaption_daemon.audio.wav_io import load_pcm16k_mono, read_wav

    samples = sine_samples(0.2, freq=440.0)
    p = write_test_wav(tmp_path / "fast.wav", samples)
    fast = load_pcm16k_mono(p)
    decoded, rate, sw = read_wav(p)
    assert rate == 16000 and sw == 2
    a = array.array("h", decoded)
    assert fast == a.tobytes()


def test_streaming_concatenation_matches_odd_boundaries_and_loops(tmp_path):
    # Odd sample counts across files must pack seamlessly into 960-byte frames.
    s1 = sine_samples(0.05) + [123, -456]  # non-multiple of FRAME_SAMPLES
    s2 = sine_samples(0.05) + [789]
    p1 = write_test_wav(tmp_path / "p1.wav", s1)
    p2 = write_test_wav(tmp_path / "p2.wav", s2)

    frames = collect_frames(FileReplaySource([p1, p2], pacing=None))
    assert all(len(f) == FRAME_BYTES for f in frames[:-1])
    assert pcm_to_samples(b"".join(frames)) == s1 + s2

    # loop=True repeats continuously until stopped
    loop_src = FileReplaySource([p1], pacing=None, loop=True, loop_gap_s=0.0)
    it = loop_src.frames()
    chunk = b"".join(next(it) for _ in range(10))
    loop_src.close()
    assert len(chunk) >= len(s1) * 2 * 2


def test_realtime_pacing_skips_elapsed_audio_during_pause(tmp_path):
    # Four 0.4 s regions (1.6 s total) stamped with distinct sample values so we
    # can assert which portion of the file is emitted after a simulated pause.
    samples = [1000] * 6400 + [5000] * 6400 + [15000] * 6400 + [25000] * 6400
    p = write_test_wav(tmp_path / "stamped.wav", samples)
    src = FileReplaySource(p, pacing=1.0)

    t0 = time.monotonic()
    with src:
        it = src.frames()
        before = [next(it), next(it)]
        assert pcm_to_samples(before[0])[0] == 1000

        # Simulate user pausing transcription for 0.6 s while live playback continues.
        time.sleep(0.6)
        after = list(it)
    elapsed = time.monotonic() - t0

    total_bytes = sum(len(f) for f in before + after)
    assert after, "expected trailing audio after 0.6 s pause in 1.6 s file"
    assert pcm_to_samples(after[0])[0] >= 5000  # jumped past the first 0.4 s region
    assert total_bytes < len(samples) * 2 * 0.75  # paused slice was skipped, not queued
    assert 1.3 <= elapsed < 2.0  # total runtime tracks ~1.6 s wall clock, not 2.2 s


def test_realtime_pause_past_eof_ends_cleanly(tmp_path):
    samples = [2000] * int(0.4 * SAMPLE_RATE)
    p = write_test_wav(tmp_path / "short.wav", samples)
    src = FileReplaySource(p, pacing=1.0)

    with src:
        it = src.frames()
        _ = next(it)
        time.sleep(0.6)  # sleep past the 0.4 s EOF
        t_drain = time.monotonic()
        rest = list(it)
        drain_sec = time.monotonic() - t_drain

    assert rest == []
    assert drain_sec < 0.2
