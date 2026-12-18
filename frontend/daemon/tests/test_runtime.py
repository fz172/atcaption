"""Integration tests for the daemon runtime (REQUIREMENTS tasks P1.9 + P1.10).

Everything here runs the *real* wiring: SettingsStore → EnergyGate →
HotwordStackManager (real config files + 25 k-row airport index) → output
pipeline (real guard/normalize via the shared package) → event emission.
Only the audio source and the STT backend are faked — the fakes are exactly
the seams P1.12 (ALSA) and P1.4 (server backend) plug into.

P1.10 done-when lives here: pause mid-transmission behaves per B7 (in-flight
request finishes, pre-pause audio not lost, new audio during pause not
captured) and the status/badge events are correct.
"""

from __future__ import annotations

import array
import math
import threading
import time
from pathlib import Path
from typing import Sequence

import pytest

from atcaption_daemon.audio.base import FRAME_BYTES, AudioSource
from atcaption_daemon.hotwords.stack import HotwordStackManager
from atcaption_daemon.ipc.contract import (
    Ack,
    Diagnostics,
    GetState,
    SetCallsign,
    SetFontSize,
    SetLocation,
    SetSquelch,
    State,
    Status,
    TranscriptFinal,
    TranscriptPartial,
    decode_line,
    encode_frame,
)
from atcaption_daemon.ipc.server import IpcServer
from atcaption_daemon.runtime import DaemonRuntime
from atcaption_daemon.settings import DEFAULT_SQUELCH, SettingsStore
from atcaption_daemon.stt.server_backend import (
    InferenceError,
    ServerUnavailable,
    TranscriptionResult,
)

from test_ipc_server import ContractClient, wait_until


@pytest.fixture
def short_socket_dir():
    """AF_UNIX paths are capped at ~104 bytes; pytest's tmp_path is longer."""
    import shutil
    import tempfile

    short = Path(tempfile.mkdtemp(prefix="atc-", dir="/tmp"))
    yield short
    shutil.rmtree(short, ignore_errors=True)

# ---------------------------------------------------------------------------
# fakes: the two seams (audio source, STT backend)
# ---------------------------------------------------------------------------


def tone_frames(count: int, amplitude: float = 0.5, freq: float = 440.0) -> list[bytes]:
    out: list[bytes] = []
    for k in range(count):
        a = array.array("h")
        for i in range(FRAME_BYTES // 2):
            t = (k * (FRAME_BYTES // 2) + i) / 16000.0
            a.append(int(amplitude * 32767 * math.sin(2 * math.pi * freq * t)))
        out.append(a.tobytes())
    return out


def silence_frames(count: int) -> list[bytes]:
    return [b"\x00" * FRAME_BYTES] * count


class ScriptedSource(AudioSource):
    """Scripted frames, then an endless tail (like a live source) until closed.

    The endless tail matters: a real capture device keeps producing frames
    during silence, and the capture thread only notices a pause between
    frames. ``tail="tone"`` keeps the gate OPEN (models a transmission in
    progress when pause hits).
    """

    def __init__(self, frames: Sequence[bytes], *, tail: str = "silence") -> None:
        if tail not in ("silence", "tone"):
            raise ValueError(tail)
        self._script = list(frames)
        self._tail = tail
        self._tail_frame = tone_frames(1)[0] if tail == "tone" else silence_frames(1)[0]
        self._done = threading.Event()
        self.pulled = 0
        self.pause_calls = 0
        self.resume_calls = 0

    def open(self) -> None:
        pass

    def close(self) -> None:
        self._done.set()

    def pause(self) -> None:
        self.pause_calls += 1

    def resume(self) -> None:
        self.resume_calls += 1

    def frames(self):
        for f in self._script:
            self.pulled += 1
            yield f
        while not self._done.is_set():
            self.pulled += 1
            yield self._tail_frame


class FakeTranscriber:
    """Records calls; canned text; optional blocking + scripted failures."""

    def __init__(
        self,
        text: str = "Maintain two seven zero.",
        *,
        block: threading.Event | None = None,
        fail_times: int = 0,
        fail_with: type[Exception] = InferenceError,
    ) -> None:
        self.text = text
        self.calls: list[tuple[int, tuple[str, ...], float | None]] = []
        self.entered = threading.Event()
        self._block = block
        self._fail_times = fail_times
        self._fail_with = fail_with
        self.recovered = threading.Event()

    def transcribe(self, pcm, *, hotwords=None, hotwords_boost=None):
        self.calls.append((len(pcm), tuple(hotwords or ()), hotwords_boost))
        self.entered.set()
        if self._block is not None:
            assert self._block.wait(timeout=10), "test never released the transcriber"
        if self._fail_times > 0:
            self._fail_times -= 1
            if self._fail_with is ServerUnavailable:
                raise ServerUnavailable("fake: server died")
            raise self._fail_with(500, "fake failure")
        return TranscriptionResult(
            text=self.text,
            segments=(),
            audio_duration_sec=len(pcm) / 32000.0,
            latency_sec=0.01,
        )


# ---------------------------------------------------------------------------
# fixtures / helpers
# ---------------------------------------------------------------------------


@pytest.fixture
def stacks() -> HotwordStackManager:
    return HotwordStackManager()  # real config files + real airport index


def make_runtime(
    tmp_path: Path,
    source: AudioSource,
    transcriber: FakeTranscriber,
    stacks: HotwordStackManager,
    *,
    events: list | None = None,
    **kwargs,
) -> tuple[DaemonRuntime, SettingsStore, list]:
    store = SettingsStore(tmp_path / "settings.json")
    events = events if events is not None else []
    kwargs.setdefault("logs_dir", tmp_path / "logs")
    rt = DaemonRuntime(
        source=source,
        transcriber=transcriber,
        settings_store=store,
        stack_manager=stacks,
        version="test+model",
        emit=events.append,
        **kwargs,
    )
    return rt, store, events


def of_type(events: list, *types) -> list:
    return [e for e in events if isinstance(e, types)]


def run_utterance(rt: DaemonRuntime, source: ScriptedSource, transcriber: FakeTranscriber,
                  events: list, timeout: float = 5.0) -> TranscriptFinal:
    """Start the runtime, feed one utterance, wait for its final."""
    rt.start()
    assert wait_until(lambda: len(of_type(events, TranscriptFinal)) >= 1, timeout=timeout), (
        f"no final; events: {events!r}"
    )
    rt.stop()
    return of_type(events, TranscriptFinal)[0]


ONE_UTTERANCE = silence_frames(10) + tone_frames(20) + silence_frames(20)
TWO_UTTERANCES = ONE_UTTERANCE + tone_frames(20) + silence_frames(20)


# ---------------------------------------------------------------------------
# P1.9: end-to-end over a real socket (the done-when, with the real runtime)
# ---------------------------------------------------------------------------


def test_full_stack_over_socket(tmp_path, short_socket_dir, stacks):
    source = ScriptedSource(ONE_UTTERANCE)
    tr = FakeTranscriber(text="Cessna 123AB, maintain two seven zero.")
    rt, store, _ = make_runtime(tmp_path, source, tr, stacks)

    sock_path = short_socket_dir / "daemon.sock"
    ipc = IpcServer(
        sock_path,
        state_provider=rt.build_state,
        on_command=lambda client, cmd: _dispatch(ipc, rt, client, cmd),
    )
    rt.attach_ipc(ipc)
    ipc.start()
    # Connect BEFORE the runtime starts: the fast file source would otherwise
    # finish the utterance before any client exists.
    client = ContractClient(sock_path)
    try:
        # (re)connect pushes the state snapshot
        state = client.read_frame()
        assert isinstance(state, State)
        assert state.rx == "listening"
        assert state.version == "test+model"

        rt.start()
        client.send(SetSquelch(threshold=0.03))

        # The command's ack AND the gated utterance's final both arrive;
        # their relative order is not part of the contract — collect both.
        ack = None
        final = None
        while ack is None or final is None:
            frame = client.read_frame(timeout=5.0)
            if isinstance(frame, Ack) and ack is None:
                ack = frame
            elif isinstance(frame, TranscriptFinal):
                final = frame
        assert ack.ok and ack.cmd == "set_squelch"
        # the display post-processor formats casing and normalizes digits (§6.5)
        assert final.text == "Cessna 123AB, maintain 270."
        assert len(final.id) == 32 and all(c in "0123456789abcdef" for c in final.id)
        assert final.utc_start.endswith("Z")
        assert isinstance(final.latency_ms, int) and final.latency_ms >= 0
        assert final.is_ownship is False

        # get_state returns the message buffer (B8)
        client.send(GetState())
        state2 = None
        while not isinstance(state2, State):
            state2 = client.read_frame(timeout=5.0)
        assert [m["text"] for m in state2.messages] == [final.text]
        assert state2.messages[0]["id"] == final.id
    finally:
        client.close()
        rt.stop()
        ipc.stop()


def _dispatch(ipc, rt, client, cmd):  # noqa: ANN001 — wiring glue (as in __main__)
    reply = rt.handle_command(client, cmd)
    if reply is not None:
        ipc.send(client, reply)


# ---------------------------------------------------------------------------
# pipeline semantics
# ---------------------------------------------------------------------------


def test_final_passes_guard_and_normalize(tmp_path, stacks):
    """§6.5 B4: finals get guard + post-normalize ('two seven zero' → '270')."""
    source = ScriptedSource(ONE_UTTERANCE)
    tr = FakeTranscriber(text="Maintain two seven zero.")
    rt, _, events = make_runtime(tmp_path, source, tr, stacks)
    final = run_utterance(rt, source, tr, events)
    assert final.text == "Maintain 270."
    assert len(tr.calls) == 1
    pcm_len, hotwords, boost = tr.calls[0]
    assert pcm_len > 0 and pcm_len % 2 == 0  # s16le, whole utterance
    assert boost == pytest.approx(2.0)  # stack default boost rides the request


def test_hotwords_snapshot_rides_request(tmp_path, stacks):
    """§8: the stack snapshot (static layers + boost) is passed per request."""
    source = ScriptedSource(ONE_UTTERANCE)
    tr = FakeTranscriber()
    rt, _, events = make_runtime(tmp_path, source, tr, stacks)
    run_utterance(rt, source, tr, events)
    _, hotwords, boost = tr.calls[0]
    assert len(hotwords) > 100  # atc + airlines layers present
    assert boost == pytest.approx(2.0)  # request-level boost (B6/§6.1)


def test_ownship_flag_from_callsign(tmp_path, stacks):
    source = ScriptedSource(ONE_UTTERANCE)
    tr = FakeTranscriber(text="Cessna N532SL, downwind for 32L.")
    rt, _, events = make_runtime(tmp_path, source, tr, stacks)
    ack = rt.handle_command(None, SetCallsign(tail="N532SL"))
    assert isinstance(ack, Ack) and ack.ok
    final = run_utterance(rt, source, tr, events)
    assert final.is_ownship is True


def test_state_snapshot_exposes_hotword_stack(tmp_path, stacks):
    """§8: get_state carries the effective stack split static vs dynamic."""
    source = ScriptedSource(ONE_UTTERANCE)
    tr = FakeTranscriber()
    rt, _, _ = make_runtime(tmp_path, source, tr, stacks)
    ack = rt.handle_command(None, SetCallsign(tail="N532SL"))
    assert isinstance(ack, Ack) and ack.ok

    state = rt.build_state()
    hw = state.hotwords
    assert hw is not None
    assert hw["static_atc"] and hw["static_airlines"]  # layers 1+2 (files)
    assert isinstance(hw["overlay"], list)  # layer 3 (location-driven)
    assert hw["callsign"] == "N532SL"  # layer 4 (user-driven)
    assert hw["boost"] == pytest.approx(2.0)
    assert isinstance(hw["version"], int)
    # The diagnostics map must survive a contract round-trip unchanged.
    assert decode_line(encode_frame(state)).hotwords == hw


def test_message_buffer_keeps_last_n_oldest_first(tmp_path, stacks):
    """B8: buffer holds final payloads, oldest first (here N=3, 2 utterances)."""
    source = ScriptedSource(TWO_UTTERANCES)
    tr = FakeTranscriber(text="hello")
    rt, _, events = make_runtime(tmp_path, source, tr, stacks, buffer_n=3)
    rt.start()
    assert wait_until(lambda: len(of_type(events, TranscriptFinal)) >= 2, timeout=5.0)
    rt.stop()
    state = rt.build_state()
    assert len(state.messages) == 2
    assert all(m["text"] == "Hello" for m in state.messages)
    ids = [m["id"] for m in state.messages]
    assert len(set(ids)) == 2  # unique uuid4 hex ids (B8)


def test_buffer_trims_to_n(tmp_path, stacks):
    """With buffer_n=2 and 3 utterances, only the last 2 remain."""
    script = (
        ONE_UTTERANCE
        + tone_frames(20) + silence_frames(20)
        + tone_frames(20) + silence_frames(20)
    )
    source = ScriptedSource(script)
    tr = FakeTranscriber(text="x")
    rt, _, events = make_runtime(tmp_path, source, tr, stacks, buffer_n=2)
    rt.start()
    assert wait_until(lambda: len(of_type(events, TranscriptFinal)) >= 3, timeout=5.0)
    rt.stop()
    msgs = rt.build_state().messages
    assert len(msgs) == 2


# ---------------------------------------------------------------------------
# commands
# ---------------------------------------------------------------------------


def test_set_squelch_updates_gate_and_persists(tmp_path, stacks):
    source = ScriptedSource(silence_frames(5))
    tr = FakeTranscriber()
    rt, store, _ = make_runtime(tmp_path, source, tr, stacks)
    rt.start()
    try:
        ack = rt.handle_command(None, SetSquelch(threshold=0.25))
        assert isinstance(ack, Ack) and ack.ok
        assert rt.settings.squelch == pytest.approx(0.25)
        assert rt.gate.threshold == pytest.approx(0.25)
        # persisted (B1 unified store)
        reloaded = SettingsStore(store.path)
        assert reloaded.load().squelch == pytest.approx(0.25)
    finally:
        rt.stop()


def test_set_squelch_clamps_to_gate_range(tmp_path, stacks):
    """threshold 0 is contract-valid but the gate needs > 0 → store clamps."""
    source = ScriptedSource(silence_frames(5))
    tr = FakeTranscriber()
    rt, _, _ = make_runtime(tmp_path, source, tr, stacks)
    rt.start()
    try:
        ack = rt.handle_command(None, SetSquelch(threshold=0.0))
        assert isinstance(ack, Ack) and ack.ok
        assert rt.settings.squelch > 0
        assert rt.gate.threshold == pytest.approx(rt.settings.squelch)
    finally:
        rt.stop()


def test_set_location_by_ident(tmp_path, stacks):
    source = ScriptedSource(silence_frames(5))
    tr = FakeTranscriber()
    rt, store, events = make_runtime(tmp_path, source, tr, stacks)
    rt.start()
    try:
        ack = rt.handle_command(None, SetLocation(ident="kpao"))  # case-insensitive
        assert isinstance(ack, Ack) and ack.ok, ack
        assert rt.settings.location_ident == "KPAO"
        assert rt.settings.lat == pytest.approx(37.461102, abs=1e-4)
        stack = stacks.current()
        assert stack.overlay_id is not None
        assert stack.layer_counts.get("overlay", 0) > 0
        # diagnostics event matches the contract sample's shape (§8)
        diags = [e.msg for e in of_type(events, Diagnostics)]
        assert any("hotword overlay rebuilt" in m and "KPAO" in m for m in diags)
        # persisted
        reloaded = SettingsStore(store.path)
        assert reloaded.load().location_ident == "KPAO"
    finally:
        rt.stop()


def test_set_location_unknown_ident_rejected(tmp_path, stacks):
    source = ScriptedSource(silence_frames(5))
    tr = FakeTranscriber()
    rt, _, events = make_runtime(tmp_path, source, tr, stacks)
    rt.start()
    try:
        ack = rt.handle_command(None, SetLocation(ident="KXYZ"))
        assert isinstance(ack, Ack)
        assert ack.ok is False
        assert "not found in index" in (ack.error or "")
        assert rt.settings.location_ident is None  # unchanged
    finally:
        rt.stop()


def test_set_location_by_latlon(tmp_path, stacks):
    source = ScriptedSource(silence_frames(5))
    tr = FakeTranscriber()
    rt, _, _ = make_runtime(tmp_path, source, tr, stacks)
    rt.start()
    try:
        ack = rt.handle_command(None, SetLocation(lat=37.4611, lon=-122.2061))
        assert isinstance(ack, Ack) and ack.ok
        assert rt.settings.location_ident is None
        assert rt.settings.lat == pytest.approx(37.4611)
        assert stacks.current().overlay_id is not None
    finally:
        rt.stop()


def test_set_callsign_rejects_never_truncates(tmp_path, stacks):
    """B2: a malformed callsign is rejected with an error ack, never truncated."""
    source = ScriptedSource(silence_frames(5))
    tr = FakeTranscriber()
    rt, _, _ = make_runtime(tmp_path, source, tr, stacks)
    rt.start()
    try:
        ack = rt.handle_command(None, SetCallsign(tail="TOOLONGCALLSIGN123"))  # 17 chars
        assert isinstance(ack, Ack) and ack.ok is False
        assert rt.settings.callsign == ""  # untouched

        ack = rt.handle_command(None, SetCallsign(tail="n532sl"))
        assert isinstance(ack, Ack) and ack.ok
        assert rt.settings.callsign == "N532SL"  # normalized, not truncated
        assert stacks.current().callsign == "N532SL"  # layer 4 (B2)
    finally:
        rt.stop()


def test_settings_corrupt_falls_back_with_diagnostics(tmp_path, stacks):
    cfg = tmp_path / "settings.json"
    cfg.write_text("{ this is not json", encoding="utf-8")
    source = ScriptedSource(silence_frames(5))
    tr = FakeTranscriber()
    store = SettingsStore(cfg)
    events: list = []
    rt = DaemonRuntime(
        source=source, transcriber=tr, settings_store=store,
        stack_manager=stacks, emit=events.append,
    )
    rt.start()
    try:
        assert rt.settings.squelch == DEFAULT_SQUELCH  # defaults in effect
        warns = [e for e in of_type(events, Diagnostics) if e.level == "warn"]
        assert warns and "corrupt" in warns[0].msg
    finally:
        rt.stop()


# ---------------------------------------------------------------------------
# P1.10: pause / resume (Q7 + B7)
# ---------------------------------------------------------------------------


def test_pause_idle_stops_capture_and_resumes(tmp_path, stacks):
    source = ScriptedSource(ONE_UTTERANCE)
    tr = FakeTranscriber()
    rt, _, events = make_runtime(tmp_path, source, tr, stacks)
    rt.start()
    try:
        # let the first utterance flow, then go quiet (tail silence)
        assert wait_until(lambda: len(of_type(events, TranscriptFinal)) >= 1, timeout=5.0)
        rt.pause()
        assert rt.paused
        paused = [e for e in of_type(events, Status) if e.state == "paused"]
        assert paused and paused[-1].detail == ""
        assert wait_until(lambda: source.pause_calls == 1, timeout=2.0)

        pulled = source.pulled
        time.sleep(0.3)
        assert source.pulled == pulled  # capture halted (Q7)

        rt.resume()
        assert not rt.paused
        assert wait_until(lambda: source.resume_calls == 1, timeout=2.0)
        assert wait_until(lambda: source.pulled > pulled, timeout=2.0)  # capture restored
        # a listening status follows the paused one (badge restored)
        idx = max(i for i, e in enumerate(events) if isinstance(e, Status) and e.state == "paused")
        assert any(
            isinstance(e, Status) and e.state == "listening" for e in events[idx + 1:]
        )
    finally:
        rt.stop()


def test_pause_mid_transmission_per_b7(tmp_path, stacks):
    """The P1.10 done-when: pause while an /inference is in flight.

    Script: utterance 1 closes and its request starts (blocks on ``gate``);
    utterance 2 opens over a tone tail (still open at pause time).

    B7 semantics under test:
    * the in-flight request FINISHES (its final still reaches the UI),
    * the open utterance at pause is flushed → also transcribed (pre-pause
      audio not lost),
    * capture stops pulling frames during the pause,
    * after the drain the worker parks; resume restores everything.
    """
    gate = threading.Event()  # released by the test to finish the in-flight request
    script = ONE_UTTERANCE + tone_frames(30)  # utt2 opens over the tone tail
    source = ScriptedSource(script, tail="tone")
    tr = FakeTranscriber(text="roger", block=gate)
    # Unpaced infinite tone tail pumps >35s of frames before pause() runs unless uncapped.
    rt, _, events = make_runtime(
        tmp_path, source, tr, stacks, gate_kwargs={"max_utterance_sec": None}
    )
    rt.start()
    try:
        # wait until the first request is in flight
        assert tr.entered.wait(timeout=5.0), "transcriber never entered"

        rt.pause()
        assert wait_until(lambda: any(isinstance(e, Status) and e.state == "paused" for e in events))

        # capture halts even though the tail is still producing frames
        time.sleep(0.2)
        pulled_during_pause = source.pulled
        time.sleep(0.3)
        assert source.pulled == pulled_during_pause

        # nothing new may start while paused (the in-flight one is exempt — B7)
        assert len(tr.calls) == 1

        # release the in-flight request: it FINISHES (B7), then the flushed
        # utterance 2 drains, then the worker parks.
        gate.set()
        assert wait_until(lambda: len(of_type(events, TranscriptFinal)) >= 2, timeout=5.0)
        finals = of_type(events, TranscriptFinal)
        assert len(finals) == 2  # in-flight + flushed tail; nothing else
        assert len(tr.calls) == 2

        # resume: capture runs again, badge returns
        rt.resume()
        assert wait_until(lambda: source.pulled > pulled_during_pause, timeout=2.0)
        idx = max(i for i, e in enumerate(events) if isinstance(e, Status) and e.state == "paused")
        assert any(
            isinstance(e, Status) and e.state == "listening" for e in events[idx + 1:]
        )
    finally:
        rt.stop()  # idempotent; lets the tone tail settle


def test_pause_flushes_open_utterance(tmp_path, stacks):
    """Pre-pause audio is not lost: an open utterance at pause is flushed
    and transcribed (B7), even with no trailing silence."""
    # 10 silence + 40 tone, then a tone tail → the gate is OPEN at pause.
    source = ScriptedSource(silence_frames(10) + tone_frames(40), tail="tone")
    tr = FakeTranscriber(text="mid transmission")
    # Unpaced infinite tone tail pumps >35s of frames before pause() runs unless uncapped.
    rt, _, events = make_runtime(
        tmp_path, source, tr, stacks, gate_kwargs={"max_utterance_sec": None}
    )
    rt.start()
    try:
        assert wait_until(lambda: source.pulled > 55, timeout=5.0)  # well into the tone
        rt.pause()
        # the flushed segment gets transcribed → a final lands after the pause
        assert wait_until(lambda: len(of_type(events, TranscriptFinal)) >= 1, timeout=5.0)
        finals = of_type(events, TranscriptFinal)
        assert len(finals) == 1
        assert finals[0].text == "Mid transmission"
        pcm_len, _, _ = tr.calls[0]
        # the flushed utterance carries the pre-roll + tone audio (≥ 1 s)
        assert pcm_len >= 32000
        states = [e.state for e in of_type(events, Status)]
        assert states[-1] == "paused"  # badge stays paused through the drain
    finally:
        rt.stop()


def test_pause_during_error_state_then_resume(tmp_path, stacks):
    """Badge precedence: an explicit pause wins over a stale error badge."""
    source = ScriptedSource(ONE_UTTERANCE, tail="silence")
    tr = FakeTranscriber(fail_times=1, fail_with=InferenceError)
    rt, _, events = make_runtime(tmp_path, source, tr, stacks)
    rt.start()
    try:
        assert wait_until(
            lambda: any(isinstance(e, Status) and e.state == "error" for e in events),
            timeout=5.0,
        )
        rt.pause()
        assert rt.rx == "paused"
        rt.resume()
        assert rt.rx in ("listening", "transcribing")
    finally:
        rt.stop()


def test_server_unavailable_recovers_and_retries(tmp_path, stacks):
    """ServerUnavailable → on_server_down hook → one retry → final lands."""
    source = ScriptedSource(ONE_UTTERANCE)
    tr = FakeTranscriber(fail_times=1, fail_with=ServerUnavailable)
    hook_calls: list[int] = []

    def on_server_down() -> bool:
        hook_calls.append(1)
        return True

    rt, _, events = make_runtime(tmp_path, source, tr, stacks, on_server_down=on_server_down)
    final = run_utterance(rt, source, tr, events)
    assert final.text == "Maintain 270."  # guard+normalize ran on the retry too
    assert len(hook_calls) == 1
    assert len(tr.calls) == 2  # failed attempt + retry
    diags = [e.msg for e in of_type(events, Diagnostics)]
    assert any("recovering" in m for m in diags)


def test_server_unavailable_without_recovery_fails_segment(tmp_path, stacks):
    source = ScriptedSource(ONE_UTTERANCE)
    tr = FakeTranscriber(fail_times=1, fail_with=ServerUnavailable)
    rt, _, events = make_runtime(tmp_path, source, tr, stacks)  # no hook → no retry
    rt.start()
    try:
        assert wait_until(
            lambda: any(isinstance(e, Status) and e.state == "error" for e in events),
            timeout=5.0,
        )
        assert not of_type(events, TranscriptFinal)
        assert len(tr.calls) == 1  # no retry without a recovery hook
    finally:
        rt.stop()


def test_inference_error_surfaces_then_recovers(tmp_path, stacks):
    source = ScriptedSource(TWO_UTTERANCES)
    tr = FakeTranscriber(fail_times=1, fail_with=InferenceError)
    rt, _, events = make_runtime(tmp_path, source, tr, stacks)
    rt.start()
    try:
        assert wait_until(lambda: len(of_type(events, TranscriptFinal)) >= 1, timeout=5.0)
        errs = [e for e in of_type(events, Status) if e.state == "error"]
        assert errs  # badge went to error on the failed segment
        # final states settle back to listening once the queue drains
        assert wait_until(lambda: rt.rx == "listening", timeout=2.0)
    finally:
        rt.stop()


def test_ownship_matches_spoken_nato_and_rejects_substrings():
    from atcaption_daemon.runtime import matches_ownship

    assert matches_ownship("cessna n532sl downwind", "N532SL") is True
    assert matches_ownship("sling november 532 sierra lima, traffic", "N532SL") is True
    assert matches_ownship("532 sierra lima, cleared to land", "N532SL") is True
    assert matches_ownship("november 5 3 2 sierra, lima", "N532SL") is True
    assert matches_ownship("cessna 1532 sierra lima", "N532SL") is False
    assert matches_ownship("cessna 532 sierra", "N532SL") is False
    assert matches_ownship("runway 242 cleared", "42") is False
    assert matches_ownship("skyhawk 42 cleared", "42") is True
    assert matches_ownship("runway 42 cleared", "N42") is False
    assert matches_ownship("november 42 cleared", "N42") is True
    assert matches_ownship("Experimental 532SL downwind", "N532SL") is True
    assert matches_ownship("Cessna 2SL cleared", "N532SL") is True
    assert matches_ownship("Cessna 1532SL downwind", "N532SL") is False
    assert matches_ownship("Traffic 39H base", "N6539H") is True


def test_utc_start_matches_diaglog_wav_even_after_slow_inference(tmp_path, stacks):
    import json

    logs = tmp_path / "logs"
    (tmp_path / "settings.json").write_text(json.dumps({"v": 1, "logging_enabled": True}))
    delay = threading.Event()
    source = ScriptedSource(ONE_UTTERANCE)
    tr = FakeTranscriber(text="Cessna 123AB.", block=delay)
    rt, _, events = make_runtime(tmp_path, source, tr, stacks, logs_dir=logs)
    rt.start()
    try:
        assert tr.entered.wait(timeout=5.0)
        time.sleep(1.2)  # force >1s inference lag across second boundary
        delay.set()
        assert wait_until(lambda: len(of_type(events, TranscriptFinal)) == 1, timeout=5.0)
    finally:
        rt.stop()
    final = of_type(events, TranscriptFinal)[0]
    row = json.loads((logs / "transcripts.jsonl").read_text().splitlines()[0])
    assert row["utc_start"] == final.utc_start
    compact = final.utc_start.replace(":", "").replace("-", "")
    assert row["audio_file"] == f"{compact}.wav"


def test_set_font_size_persists_clamps_and_updates_state(tmp_path, stacks):
    source = ScriptedSource(ONE_UTTERANCE)
    tr = FakeTranscriber()
    rt, store, _ = make_runtime(tmp_path, source, tr, stacks)
    rt.start()
    try:
        assert rt.build_state().settings["font_size_pt"] == 24

        ack = rt.handle_command(None, SetFontSize(pt=28))
        assert isinstance(ack, Ack) and ack.ok
        assert rt.build_state().settings["font_size_pt"] == 28
        assert SettingsStore(store.path).load().font_size == 28

        ack_hi = rt.handle_command(None, SetFontSize(pt=99))
        assert isinstance(ack_hi, Ack) and ack_hi.ok
        assert rt.build_state().settings["font_size_pt"] == 34

        ack_lo = rt.handle_command(None, SetFontSize(pt=10))
        assert isinstance(ack_lo, Ack) and ack_lo.ok
        assert rt.build_state().settings["font_size_pt"] == 18
    finally:
        rt.stop()


def test_location_faa_code_resolves_full_name_and_persists_across_restart(tmp_path, stacks):
    source1 = ScriptedSource(ONE_UTTERANCE)
    rt1, store1, _ = make_runtime(tmp_path, source1, FakeTranscriber(), stacks)
    rt1.start()
    try:
        ack = rt1.handle_command(None, SetLocation(ident="E16"))
        assert isinstance(ack, Ack) and ack.ok
        state1 = rt1.build_state()
        assert state1.settings["location"] == "KE16"
        assert state1.settings["location_name"] == "San Martin Airport"
        assert state1.settings["location_source"] == "manual"
    finally:
        rt1.stop()

    # Fresh runtime instance reading the persisted settings.json from disk.
    store2 = SettingsStore(store1.path)
    rt2 = DaemonRuntime(
        source=ScriptedSource(ONE_UTTERANCE),
        transcriber=FakeTranscriber(),
        settings_store=store2,
        stack_manager=stacks,
        version="test+model",
    )
    rt2.start()
    try:
        state2 = rt2.build_state()
        assert state2.settings["location"] == "KE16"
        assert state2.settings["location_name"] == "San Martin Airport"
        assert state2.settings["location_source"] == "manual"
    finally:
        rt2.stop()


def test_gate_open_emits_empty_partial_with_same_id_as_final(tmp_path, stacks):
    gate = threading.Event()
    source = ScriptedSource(ONE_UTTERANCE)
    tr = FakeTranscriber(text="Cessna 123AB, cleared for takeoff.", block=gate)
    rt, _, events = make_runtime(tmp_path, source, tr, stacks)
    rt.start()
    try:
        assert tr.entered.wait(timeout=5.0), "transcriber never entered"
        assert wait_until(lambda: len(of_type(events, TranscriptPartial)) >= 1, timeout=2.0)
        partial = of_type(events, TranscriptPartial)[0]
        assert partial.text == ""
        assert partial.is_ownship is False
        assert rt.rx == "transcribing"

        gate.set()
        assert wait_until(lambda: len(of_type(events, TranscriptFinal)) >= 1, timeout=5.0)
        final = of_type(events, TranscriptFinal)[0]
        assert final.id == partial.id
        assert final.utc_start == partial.utc_start
        assert wait_until(lambda: rt.rx == "listening", timeout=2.0)
    finally:
        gate.set()
        rt.stop()


def test_runtime_passes_location_context_to_postprocessor(tmp_path):
    from atcaption_daemon.hotwords.stack import HotwordStackManager, Location
    from atcaption_daemon.hotwords.overlay import find_airports_module

    index = tmp_path / "airport_coords.csv"
    index.write_text(
        "ident,name,spoken_name,type,municipality,lat,lon\n"
        "KE16,San Martin Airport,San Martin,small_airport,San Martin,37.0816,-121.5970\n"
    )
    runways = tmp_path / "airport_runways.csv"
    runways.write_text("ident,runways\nKE16,14|32\n")
    atc = tmp_path / "atc.txt"
    atc.write_text("roger\n")
    airlines = tmp_path / "airlines.txt"
    airlines.write_text("Cessna 172\n")

    mgr = HotwordStackManager(
        atc_file=atc,
        airlines_file=airlines,
        index_file=index,
        runways_file=runways,
        airports_mod=find_airports_module(),
    )

    source = ScriptedSource(ONE_UTTERANCE)
    tr = FakeTranscriber(
        text="San martine traffic, experimental 532 sierra lima runway 414, altimeter 3029."
    )
    rt, _, events = make_runtime(tmp_path, source, tr, mgr)
    ack = rt.handle_command(None, SetLocation(ident="KE16"))
    assert isinstance(ack, Ack) and ack.ok
    final = run_utterance(rt, source, tr, events)
    assert final.text == (
        "San Martin traffic, experimental 532SL Runway 14, altimeter 30.29."
    )


def test_real_daemon_stack_uses_populated_airport_runways(tmp_path):
    """Default HotwordStackManager() loads config/airport_runways.csv end to end."""
    mgr = HotwordStackManager()

    # E16 / San Martin (runways 14/32)
    s1 = ScriptedSource(ONE_UTTERANCE)
    t1 = FakeTranscriber(
        text="San Martin traffic experimental 532 sierra lima going to the runway 414."
    )
    rt1, _, ev1 = make_runtime(tmp_path / "e16", s1, t1, mgr)
    ack1 = rt1.handle_command(None, SetLocation(ident="E16"))
    assert isinstance(ack1, Ack) and ack1.ok
    cur1 = mgr.current()
    assert cur1.active_airport == "San Martin"
    assert "14" in cur1.active_runways and "32" in cur1.active_runways
    f1 = run_utterance(rt1, s1, t1, ev1)
    assert f1.text == "San Martin traffic experimental 532SL going to the Runway 14."

    # KPAO / Palo Alto (runways 13/31)
    s2 = ScriptedSource(ONE_UTTERANCE)
    t2 = FakeTranscriber(text="Right base 10331.")
    rt2, _, ev2 = make_runtime(tmp_path / "kpao", s2, t2, mgr)
    ack2 = rt2.handle_command(None, SetLocation(ident="KPAO"))
    assert isinstance(ack2, Ack) and ack2.ok
    cur2 = mgr.current()
    assert "13" in cur2.active_runways and "31" in cur2.active_runways
    f2 = run_utterance(rt2, s2, t2, ev2)
    assert f2.text == "Right base 31."


def test_runtime_emits_queue_depth_and_drop_count(tmp_path, stacks):
    """Status and build_state() expose live queue_depth, queue_capacity, queue_dropped."""
    gate = threading.Event()
    script = (
        ONE_UTTERANCE
        + tone_frames(20) + silence_frames(20)
        + tone_frames(20) + silence_frames(20)
        + tone_frames(20) + silence_frames(20)
    )
    source = ScriptedSource(script)
    tr = FakeTranscriber(text="Roger.", block=gate)
    rt, _, events = make_runtime(tmp_path, source, tr, stacks, queue_maxsize=1)
    rt.start()
    try:
        assert tr.entered.wait(timeout=5.0)
        assert wait_until(
            lambda: any(
                isinstance(e, Status) and (e.queue_dropped or 0) >= 1
                for e in events
            ),
            timeout=5.0,
        )
        snap = rt.build_state()
        assert snap.queue_capacity == 1
        assert snap.queue_depth is not None and 0 <= snap.queue_depth <= 1
        assert snap.queue_dropped is not None and snap.queue_dropped >= 1

        gate.set()
        assert wait_until(lambda: rt.rx == "listening", timeout=5.0)
        statuses = of_type(events, Status)
        assert statuses[-1].queue_depth == 0
        assert statuses[-1].queue_capacity == 1
        assert statuses[-1].queue_dropped == snap.queue_dropped
    finally:
        gate.set()
        rt.stop()