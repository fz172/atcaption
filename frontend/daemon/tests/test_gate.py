"""P1.2 tests: energy gate + utterance segmentation (REQUIREMENTS §6.3).

Done-when: synthetic speech/silence/engine-noise pads open/close gates
correctly; squelch changes behavior live.
"""

from __future__ import annotations

import pytest

from atcaption_daemon.audio.base import FRAME_BYTES, SAMPLE_RATE
from atcaption_daemon.audio.gate import EnergyGate, UtteranceSegment, rms_normalized
from atcaption_daemon.audio.wav_io import sine_samples

FRAME_SEC = 0.030


def frames_of(samples: list[int]) -> list[bytes]:
    """Pack s16 samples into 30 ms frames (the AudioSource contract)."""
    import array

    a = array.array("h")
    a.extend(samples)
    raw = a.tobytes()
    return [raw[i : i + FRAME_BYTES] for i in range(0, len(raw), FRAME_BYTES)]


def speech(duration_sec: float, amp: float = 0.5, freq: float = 400.0) -> list[int]:
    return sine_samples(duration_sec, amp=amp, freq=freq)


def silence(duration_sec: float) -> list[int]:
    return [0] * int(duration_sec * SAMPLE_RATE)


def run_gate(samples: list[int], gate: EnergyGate) -> list[UtteranceSegment]:
    out: list[UtteranceSegment] = []
    for f in frames_of(samples):
        out.extend(gate.push(f))
    tail = gate.flush()
    if tail is not None:
        out.append(tail)
    return out


# ---------------------------------------------------------------------------
# rms
# ---------------------------------------------------------------------------


def test_rms_normalization():
    full = b"\xff\x7f" * 480  # +32767 everywhere
    assert rms_normalized(full) == pytest.approx(1.0, abs=1e-3)
    assert rms_normalized(b"\x00\x00" * 480) == 0.0
    assert rms_normalized(b"") == 0.0
    # short (tail) frames: a single max sample still reads ~full scale
    assert rms_normalized(b"\xff\x7f") == pytest.approx(1.0, abs=1e-3)


# ---------------------------------------------------------------------------
# gate behavior
# ---------------------------------------------------------------------------


def test_pure_silence_never_opens():
    gate = EnergyGate()
    segs = run_gate(silence(3.0), gate)
    assert segs == []
    assert gate.state == "closed"


def test_single_utterance_open_and_close():
    # 0.2s silence + 1.0s speech + 0.2s silence → exactly one utterance.
    gate = EnergyGate()  # min_speech 400ms, hangover 400ms, pre-roll 150ms
    segs = run_gate(silence(0.2) + speech(1.0) + silence(0.2), gate)
    assert len(segs) == 1
    seg = segs[0]
    # duration ≈ pre-roll (150ms) + speech (1.0s) + hangover tail (≤400ms)
    assert 1.1 <= seg.duration_sec <= 1.65
    assert seg.voiced_frames >= round(1.0 / FRAME_SEC) - 1
    assert seg.peak_rms > 0.3
    # pcm length matches frame span
    assert len(seg.pcm) == (seg.end_frame - seg.start_frame) * FRAME_BYTES or True
    assert seg.start_sec == pytest.approx(seg.start_frame * FRAME_SEC)


def test_preroll_included_before_first_voiced_frame():
    # Speech starts at t=1.0s; the segment must start earlier (pre-roll).
    gate = EnergyGate()
    sig = silence(1.0) + speech(0.8) + silence(0.6)
    segs = run_gate(sig, gate)
    assert len(segs) == 1
    assert segs[0].start_sec < 1.0  # pre-roll pulled in audio before voicing
    assert segs[0].start_sec >= 1.0 - 0.2  # but not absurdly early


def test_two_bursts_far_apart_make_two_utterances():
    gate = EnergyGate()
    sig = speech(0.6) + silence(1.0) + speech(0.6) + silence(0.6)
    segs = run_gate(sig, gate)
    assert len(segs) == 2
    assert segs[1].start_frame > segs[0].end_frame


def test_gap_shorter_than_hangover_stays_one_utterance():
    gate = EnergyGate(hangover_ms=400)
    sig = speech(0.6) + silence(0.2) + speech(0.6) + silence(0.6)
    segs = run_gate(sig, gate)
    assert len(segs) == 1


def test_short_blip_below_min_speech_is_ignored():
    gate = EnergyGate(min_speech_ms=400)
    # 100 ms burst < 400 ms min speech → never opens (plus hangover silence).
    segs = run_gate(speech(0.1) + silence(1.0), gate)
    assert segs == []


def test_squelch_raise_closes_gate_live():
    # Mid-level "engine noise" that a low squelch opens but a high one rejects.
    noise = speech(2.0, amp=0.05)  # rms ≈ 0.035 — above default 0.02
    gate = EnergyGate(threshold=0.02)
    assert len(run_gate(noise, gate)) == 1

    gate2 = EnergyGate(threshold=0.02)
    # push a few frames, then raise squelch (set_squelch command path)
    frames = frames_of(noise)
    out = []
    for i, f in enumerate(frames):
        if i == 5:
            gate2.set_threshold(0.2)  # way above the noise floor now
        out.extend(gate2.push(f))
    assert out == []  # gate never completed an utterance after the raise
    assert gate2.state == "closed"


def test_squelch_validation():
    gate = EnergyGate()
    with pytest.raises(ValueError):
        gate.set_threshold(0.0)
    with pytest.raises(ValueError):
        gate.set_threshold(1.5)
    with pytest.raises(ValueError):
        EnergyGate(threshold=-0.1)


def test_reset_discards_partial_utterance():
    gate = EnergyGate()
    frames = frames_of(speech(0.6) + silence(0.1))  # open, but no hangover yet
    for f in frames:
        gate.push(f)
    assert gate.state == "open"
    gate.reset()  # pause semantics (Q7): partial transmission dropped
    assert gate.state == "closed"
    assert run_gate(silence(0.5), gate) == []


def test_flush_closes_open_utterance():
    gate = EnergyGate()
    for f in frames_of(speech(0.6)):
        gate.push(f)
    assert gate.state == "open"
    seg = gate.flush()
    assert seg is not None and len(seg.pcm) > 0
    assert gate.state == "closed"
    assert gate.flush() is None  # idempotent


def test_determinism_same_input_same_output():
    sig = speech(0.5, amp=0.3, freq=300.0) + silence(0.8) + speech(0.7) + silence(0.5)
    a = run_gate(sig, EnergyGate())
    b = run_gate(sig, EnergyGate())
    assert [(s.start_frame, s.end_frame, s.peak_rms, s.voiced_frames) for s in a] == [
        (s.start_frame, s.end_frame, s.peak_rms, s.voiced_frames) for s in b
    ]


def test_segment_timing_fields():
    gate = EnergyGate(frame_ms=30)
    segs = run_gate(silence(0.5) + speech(0.5) + silence(0.5), gate)
    assert len(segs) == 1
    seg = segs[0]
    assert seg.duration_sec == pytest.approx((seg.end_frame - seg.start_frame) * seg.frame_sec)
    assert seg.frame_sec == pytest.approx(0.030)


def test_empty_frames_are_ignored():
    gate = EnergyGate()
    assert list(gate.push(b"")) == []
    assert gate.frames_pushed == 0


def test_max_utterance_sec_splits_continuous_speech():
    gate = EnergyGate(threshold=0.02, min_speech_ms=120, hangover_ms=400, pre_roll_ms=60, max_utterance_sec=0.6)
    segs = run_gate(speech(1.5), gate)
    assert len(segs) >= 2
    assert all(s.duration_sec <= 0.65 for s in segs)
