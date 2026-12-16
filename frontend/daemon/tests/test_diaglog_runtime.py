"""P1.11 wiring tests — the §9 recorder inside the real DaemonRuntime.

The unit-level recorder contract lives in test_diaglog.py; here the done-when
lives: toggle ON via the contract command → capped logs appear under the
configured root (WAV per gated utterance + transcripts.jsonl with the exact
§9 field set + events.jsonl), toggle OFF → writes stop, the recording
indicator event fires, and a broken log root degrades to a warn diagnostic
instead of killing the daemon.
"""

from __future__ import annotations

import json
import threading
import wave
from pathlib import Path

from atcaption_daemon.audio.base import FRAME_BYTES, AudioSource
from atcaption_daemon.ipc.contract import Diagnostics, SetLogging, TranscriptFinal
from test_diaglog import read_jsonl
from test_ipc_server import wait_until
from test_runtime import (
    ONE_UTTERANCE,
    FakeTranscriber,
    ScriptedSource,
    make_runtime,
    of_type,
    silence_frames,
    tone_frames,
)

from atcaption_daemon.hotwords.stack import HotwordStackManager


class TwoPhaseSource(AudioSource):
    """Gate → phase 1 → gate → phase 2 → tail.

    Lets a test flip ``set_logging`` *between* two utterances deterministically
    (the capture thread parks on the events, not on sleeps): release phase 1
    only after logging is ON, phase 2 only after it is OFF.
    """

    def __init__(self, phase1, phase2) -> None:
        self._phase1 = list(phase1)
        self._phase2 = list(phase2)
        self._go1 = threading.Event()
        self._go2 = threading.Event()
        self._done = threading.Event()

    def open(self) -> None:
        pass

    def close(self) -> None:
        self._done.set()
        self._go1.set()
        self._go2.set()

    def frames(self):
        assert self._go1.wait(timeout=10), "test never released phase 1"
        yield from self._phase1
        assert self._go2.wait(timeout=10), "test never released phase 2"
        yield from self._phase2
        while not self._done.is_set():
            yield b"\x00" * FRAME_BYTES


def run_one_utterance(tmp_path, logs_dir, *, settings_doc=None):
    """Standard rig: real stacks + fake STT, one gated utterance, final awaited."""
    if settings_doc is not None:
        (tmp_path / "settings.json").write_text(json.dumps(settings_doc))
    stacks = HotwordStackManager()
    source = ScriptedSource(ONE_UTTERANCE)
    tr = FakeTranscriber(text="Cessna 123AB, maintain two seven zero.")
    rt, store, events = make_runtime(
        tmp_path, source, tr, stacks, logs_dir=logs_dir
    )
    return rt, stacks, source, tr, events


# ---------------------------------------------------------------------------
# default ON (§9) + explicit OFF
# ---------------------------------------------------------------------------


def test_logging_on_by_default_records_segment_and_transcript(tmp_path):
    logs = tmp_path / "logs"
    rt, stacks, source, tr, events = run_one_utterance(tmp_path, logs)
    rt.start()
    assert rt.settings.logging_enabled is True
    assert (logs / "segments").is_dir(), "default-on logging must start the recorder at boot"
    assert wait_until(lambda: of_type(events, TranscriptFinal)), events
    rt.stop()
    assert len(list((logs / "segments").glob("*.wav"))) == 1
    assert len(read_jsonl(logs / "transcripts.jsonl")) == 1


def test_logging_disabled_in_settings_writes_nothing(tmp_path):
    logs = tmp_path / "logs"
    rt, stacks, source, tr, events = run_one_utterance(
        tmp_path, logs, settings_doc={"v": 1, "logging_enabled": False}
    )
    rt.start()
    assert rt.settings.logging_enabled is False
    assert wait_until(lambda: of_type(events, TranscriptFinal)), events
    rt.stop()
    assert not logs.exists(), "recorder must not touch the disk while disabled"


# ---------------------------------------------------------------------------
# toggle ON via the contract command → logs appear
# ---------------------------------------------------------------------------


def test_toggle_on_records_segment_transcript_and_events(tmp_path):
    logs = tmp_path / "logs"
    (tmp_path / "settings.json").write_text(json.dumps({"v": 1, "logging_enabled": False}))
    source = TwoPhaseSource(ONE_UTTERANCE, [])  # held until logging is ON
    tr = FakeTranscriber(text="Cessna 123AB, maintain two seven zero.")
    rt, store, events = make_runtime(
        tmp_path, source, tr, HotwordStackManager(), logs_dir=logs
    )
    rt.start()

    ack = rt.handle_command(None, SetLogging(enabled=True))
    assert ack.ok is True
    source._go1.set()
    assert wait_until(lambda: of_type(events, TranscriptFinal)), events
    rt.stop()

    # indicator event to the UI (§9 privacy) + persisted flag
    on_msgs = [e.msg for e in of_type(events, Diagnostics) if "recording ON" in e.msg]
    assert on_msgs and str(logs) in on_msgs[0]
    assert rt.settings.logging_enabled is True

    # WAV segment: gated speech only, readable, correct format
    wavs = sorted((logs / "segments").glob("*.wav"))
    assert len(wavs) == 1
    with wave.open(str(wavs[0]), "rb") as wf:
        assert (wf.getnchannels(), wf.getsampwidth(), wf.getframerate()) == (1, 2, 16_000)
        assert wf.getnframes() > 0

    # transcripts.jsonl: the exact §9 field set + WAV correlation
    lines = read_jsonl(logs / "transcripts.jsonl")
    assert len(lines) == 1
    doc = lines[0]
    for key in (
        "utc_start", "text_final", "latency_ms", "model_version",
        "hotword_overlay_id", "settings_snapshot_hash", "audio_file",
    ):
        assert key in doc, key
    assert doc["text_final"] and "maintain 270" in doc["text_final"].lower()  # §6.5 normalized
    assert doc["model_version"] == "test+model"
    assert doc["audio_file"] == wavs[0].name
    assert len(doc["settings_snapshot_hash"]) == 12
    assert doc["utc_start"].endswith("Z")

    # events.jsonl: lifecycle + the toggle diagnostic itself
    # (daemon_started is NOT here: the recorder wasn't running at boot)
    evs = read_jsonl(logs / "events.jsonl")
    kinds = [e.get("event") for e in evs]
    assert "recording_started" in kinds
    assert any("recording ON" in e.get("msg", "") for e in evs)


def test_boot_with_logging_enabled_in_settings(tmp_path):
    logs = tmp_path / "logs"
    rt, stacks, source, tr, events = run_one_utterance(
        tmp_path, logs, settings_doc={"v": 1, "logging_enabled": True}
    )
    rt.start()
    assert (logs / "segments").is_dir(), "boot-time toggle must start the recorder"
    assert wait_until(lambda: of_type(events, TranscriptFinal)), events
    rt.stop()
    assert len(list((logs / "segments").glob("*.wav"))) == 1
    assert len(read_jsonl(logs / "transcripts.jsonl")) == 1


# ---------------------------------------------------------------------------
# toggle OFF → writes stop (done-when)
# ---------------------------------------------------------------------------


def test_toggle_off_stops_writes_between_utterances(tmp_path):
    logs = tmp_path / "logs"
    phase2 = tone_frames(20) + silence_frames(20)
    source = TwoPhaseSource(ONE_UTTERANCE, phase2)
    tr = FakeTranscriber()
    rt, store, events = make_runtime(
        tmp_path, source, tr, HotwordStackManager(), logs_dir=logs
    )
    rt.start()

    # logging ON *before* utterance 1 flows
    ack = rt.handle_command(None, SetLogging(enabled=True))
    assert ack.ok
    source._go1.set()
    assert wait_until(lambda: len(of_type(events, TranscriptFinal)) >= 1, timeout=5)
    assert len(list((logs / "segments").glob("*.wav"))) == 1  # utterance 1 recorded

    ack = rt.handle_command(None, SetLogging(enabled=False))
    assert ack.ok
    assert wait_until(
        lambda: any("recording OFF" in e.msg for e in of_type(events, Diagnostics))
    )

    source._go2.set()  # utterance 2 — now unrecorded
    assert wait_until(lambda: len(of_type(events, TranscriptFinal)) >= 2, timeout=5)
    rt.stop()

    assert len(list((logs / "segments").glob("*.wav"))) == 1, "writes must stop at toggle-off"
    assert len(read_jsonl(logs / "transcripts.jsonl")) == 1
    kinds = [e.get("event") for e in read_jsonl(logs / "events.jsonl")]
    assert "recording_stopped" in kinds
    assert rt.settings.logging_enabled is False


# ---------------------------------------------------------------------------
# degradation paths
# ---------------------------------------------------------------------------


def test_unwritable_log_root_degrades_to_warn(tmp_path):
    blocker = tmp_path / "blocker"
    blocker.write_text("I am a file, not a directory")
    rt, stacks, source, tr, events = run_one_utterance(tmp_path, blocker / "logs")
    rt.start()
    ack = rt.handle_command(None, SetLogging(enabled=True))
    assert ack.ok is True  # the flag persists; logging degrades honestly
    warns = [e.msg for e in of_type(events, Diagnostics) if "unavailable" in e.msg]
    assert warns, events
    assert wait_until(lambda: of_type(events, TranscriptFinal)), events  # daemon lives on
    rt.stop()


def test_source_diagnostics_funnel_into_event_log(tmp_path):
    logs = tmp_path / "logs"
    rt, stacks, source, tr, events = run_one_utterance(tmp_path, logs)
    rt.start()
    rt.handle_command(None, SetLogging(enabled=True))
    assert source.diagnostics_hook is not None  # runtime installed the hook (§5)

    source.diagnostics_hook("warn", "synthetic clipping on 'plughw:1,0'")
    assert wait_until(
        lambda: any("synthetic clipping" in e.msg for e in of_type(events, Diagnostics))
    )
    assert wait_until(lambda: (logs / "events.jsonl").is_file())
    assert wait_until(
        lambda: any("synthetic clipping" in e.get("msg", "") for e in read_jsonl(logs / "events.jsonl"))
    )
    rt.stop()
