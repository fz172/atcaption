"""P1.11 — DiagnosticRecorder unit tests (§9).

Covers: WAV segment writing (readable back, correct format, chronological
names), the exact transcripts.jsonl field set, events.jsonl, the rolling cap
(both 512 MB and ≈2-flight-hour variants, oldest-first), resume accounting
across restarts, settings hashing, and the degraded paths (not started →
no-ops; unwritable root → OSError for the runtime to degrade on).
"""

from __future__ import annotations

import json
import wave
from pathlib import Path

import pytest

from atcaption_daemon.diaglog import (
    DiagnosticRecorder,
    settings_snapshot_hash,
)
from atcaption_daemon.settings import Settings

PCM = (b"\x01\x00" * 800) + (b"\xfe\xff" * 800)  # 1600 samples = 0.1 s @ 16 kHz
UTC = "2026-12-11T12:35:10Z"


@pytest.fixture
def rec(tmp_path: Path) -> DiagnosticRecorder:
    r = DiagnosticRecorder(tmp_path / "logs", max_bytes=10 * 1024 * 1024)
    r.start()
    yield r
    r.stop()


def read_jsonl(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


# ---------------------------------------------------------------------------
# segments
# ---------------------------------------------------------------------------


def test_segment_writes_readable_wav(rec, tmp_path):
    name = rec.record_segment(PCM, duration_sec=0.1, utc_start=UTC)
    assert name == "20261211T123510Z.wav"
    path = tmp_path / "logs" / "segments" / name
    with wave.open(str(path), "rb") as wf:
        assert wf.getnchannels() == 1
        assert wf.getsampwidth() == 2
        assert wf.getframerate() == 16_000
        assert wf.getnframes() == len(PCM) // 2
        assert wf.readframes(wf.getnframes()) == PCM


def test_segment_names_sort_chronologically_and_collide_safe(rec, tmp_path):
    seg = tmp_path / "logs" / "segments"
    a = rec.record_segment(PCM, duration_sec=0.1, utc_start="2026-12-11T12:35:10Z")
    b = rec.record_segment(PCM, duration_sec=0.1, utc_start="2026-12-11T12:35:09Z")
    c = rec.record_segment(PCM, duration_sec=0.1, utc_start="2026-12-11T12:35:10Z")  # collide
    assert sorted(p.name for p in seg.glob("*.wav")) == [b, c, a]  # '-' < '.' in ASCII
    assert c == "20261211T123510Z-2.wav"


# ---------------------------------------------------------------------------
# transcripts / events
# ---------------------------------------------------------------------------


def test_final_line_carries_the_exact_section9_fields(rec, tmp_path):
    audio = rec.record_segment(PCM, duration_sec=0.1, utc_start=UTC)
    rec.record_final(
        utc_start=UTC,
        text_final="roger, maintain two seven zero.",
        latency_ms=123,
        model_version="abc1234+model-q8_0",
        hotword_overlay_id="ov-20261211-001",
        settings_hash="deadbeefcafe",
        audio_file=audio,
    )
    lines = read_jsonl(tmp_path / "logs" / "transcripts.jsonl")
    assert len(lines) == 1
    doc = lines[0]
    for key in (
        "utc_start",
        "text_final",
        "latency_ms",
        "model_version",
        "hotword_overlay_id",
        "settings_snapshot_hash",
    ):
        assert key in doc, key
    assert doc["text_final"] == "roger, maintain two seven zero."
    assert doc["latency_ms"] == 123
    assert doc["model_version"] == "abc1234+model-q8_0"
    assert doc["hotword_overlay_id"] == "ov-20261211-001"
    assert doc["settings_snapshot_hash"] == "deadbeefcafe"
    assert doc["audio_file"] == audio  # correlation to the WAV


def test_event_lines(rec, tmp_path):
    rec.record_event("warn", "input clipping on 'plughw:1,0'", source="alsa")
    rec.record_event("info", "daemon started", event="daemon_started", version="x")
    lines = read_jsonl(tmp_path / "logs" / "events.jsonl")
    assert len(lines) == 2
    assert lines[0]["level"] == "warn" and lines[0]["msg"].startswith("input clipping")
    assert lines[0]["source"] == "alsa"
    assert lines[1]["event"] == "daemon_started" and lines[1]["version"] == "x"
    assert "recorded_at" in lines[0] and lines[0]["recorded_at"].endswith("Z")


# ---------------------------------------------------------------------------
# rolling cap (§9: ≈2 flight-hours OR 512 MB, whichever first)
# ---------------------------------------------------------------------------


def test_byte_cap_prunes_oldest_first(rec, tmp_path):
    rec._max_bytes = 5 * len(PCM) + 44  # room for ~5 segments (WAV header ≈44 B)
    names = [
        rec.record_segment(PCM, duration_sec=0.1, utc_start=f"2026-12-11T12:00:{i:02d}Z")
        for i in range(10)
    ]
    seg = tmp_path / "logs" / "segments"
    present = sorted(p.name for p in seg.glob("*.wav"))
    assert len(present) <= 6
    assert names[-1] in present  # newest always survives
    assert names[0] not in present  # oldest pruned first
    assert rec.stats()["segments_pruned"] == 10 - len(present)
    assert rec.stats()["segment_bytes"] <= rec._max_bytes


def test_audio_hours_cap_prunes(rec, tmp_path):
    rec._max_audio_sec = 0.25  # ≈ a quarter second of gated audio
    for i in range(6):  # 0.1 s each → at most 2 survive
        rec.record_segment(PCM, duration_sec=0.1, utc_start=f"2026-12-11T13:00:{i:02d}Z")
    assert rec.stats()["segment_audio_sec"] <= 0.25 + 1e-9
    seg = tmp_path / "logs" / "segments"
    assert len(list(seg.glob("*.wav"))) <= 3


def test_cap_resumes_across_restart(tmp_path):
    root = tmp_path / "logs"
    r1 = DiagnosticRecorder(root, max_audio_sec=0.25)
    r1.start()
    for i in range(6):
        r1.record_segment(PCM, duration_sec=0.1, utc_start=f"2026-12-11T14:00:{i:02d}Z")
    r1.stop()
    kept = sorted(p.name for p in (root / "segments").glob("*.wav"))

    r2 = DiagnosticRecorder(root, max_audio_sec=0.25)
    r2.start()  # re-scans the directory → ledger accounting continues
    assert r2.stats()["segment_audio_sec"] <= 0.25 + 1e-9
    assert sorted(p.name for p in (root / "segments").glob("*.wav")) == kept
    r2.stop()


# ---------------------------------------------------------------------------
# gating + degradation
# ---------------------------------------------------------------------------


def test_not_started_is_a_noop(tmp_path):
    r = DiagnosticRecorder(tmp_path / "never-started")
    assert not r.enabled
    assert r.record_segment(PCM, duration_sec=0.1, utc_start=UTC) is None
    r.record_final(utc_start=UTC, text_final="x", latency_ms=1, model_version="v",
                   hotword_overlay_id=None, settings_hash="h")
    r.record_event("info", "x")
    assert not (tmp_path / "never-started").exists()  # nothing created, nothing written


def test_unwritable_root_raises_oserror_for_the_runtime(tmp_path):
    blocker = tmp_path / "i-am-a-file"
    blocker.write_text("not a directory")
    r = DiagnosticRecorder(blocker / "logs")
    with pytest.raises(OSError):
        r.start()
    assert not r.enabled


def test_stop_then_record_is_safe(rec):
    name = rec.record_segment(PCM, duration_sec=0.1, utc_start=UTC)
    assert name is not None
    rec.stop()
    assert not rec.enabled
    assert rec.record_segment(PCM, duration_sec=0.1, utc_start=UTC) is None
    rec.record_final(utc_start=UTC, text_final="x", latency_ms=1, model_version="v",
                     hotword_overlay_id=None, settings_hash="h")  # no raise


# ---------------------------------------------------------------------------
# settings snapshot hash (§9 field)
# ---------------------------------------------------------------------------


def test_settings_snapshot_hash():
    s1 = Settings()
    s2 = Settings()
    s3 = Settings(squelch=0.05)
    h1, h2, h3 = settings_snapshot_hash(s1), settings_snapshot_hash(s2), settings_snapshot_hash(s3)
    assert h1 == h2  # deterministic
    assert h1 != h3  # any change moves it
    assert len(h1) == 12 and all(c in "0123456789abcdef" for c in h1)


def test_concurrent_record_and_stop_is_safe(tmp_path):
    import threading

    r = DiagnosticRecorder(tmp_path / "logs")
    r.start()
    errors: list[BaseException] = []

    def writer() -> None:
        try:
            for i in range(50):
                r.record_event("info", f"msg-{i}")
                r.record_final(
                    utc_start=UTC,
                    text_final="ok",
                    latency_ms=10,
                    model_version="v",
                    hotword_overlay_id=None,
                    settings_hash="h",
                )
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    t = threading.Thread(target=writer)
    t.start()
    r.stop()
    t.join(timeout=5.0)
    assert errors == []


def test_failed_prune_does_not_corrupt_ledger(tmp_path, monkeypatch):
    r = DiagnosticRecorder(tmp_path / "logs", max_bytes=len(PCM) + 200)
    r.start()
    r.record_segment(PCM, duration_sec=0.1, utc_start="2026-12-11T12:00:00Z")
    before = r.stats()
    assert before["segments_kept"] == 1

    orig_unlink = Path.unlink

    def fail_unlink(self, missing_ok=False):
        raise PermissionError("locked")

    monkeypatch.setattr(Path, "unlink", fail_unlink)
    try:
        r.record_segment(PCM, duration_sec=0.1, utc_start="2026-12-11T12:00:01Z")
    finally:
        monkeypatch.setattr(Path, "unlink", orig_unlink)
    after = r.stats()
    assert after["segments_kept"] == 2
    assert after["segments_pruned"] == 0
    assert after["segment_bytes"] > before["segment_bytes"]
    r.stop()
