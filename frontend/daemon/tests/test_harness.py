"""P2.1 tests: ``atcaption-harness`` (REQUIREMENTS §11.2).

Done-when: the corpus runs end-to-end headless at both paces. Coverage:

* unit: pacing parsing, input resolution (files / directories / playlists),
  duration computation,
* e2e with a fake STT stack: fast + 1× pacing wall-clock behavior, §7.1 wire
  events on disk (every line decodes via the contract decoder), transcript
  log filtering, pad handling (silent vs loud), live-socket mode, ``--strict``
  exit codes through ``main()``,
* e2e with the REAL crispasr stack over the 10 committed test assets
  (skipped when the model/binary are absent, e.g. CI): transcripts must match
  the manifest's deterministic baselines.
"""

from __future__ import annotations

import json
import re
import shutil
import tempfile
import threading
import time
from pathlib import Path

import pytest

from atcaption_daemon.audio.wav_io import sine_samples, write_test_wav
from atcaption_daemon.harness import (
    HarnessConfig,
    HarnessError,
    HarnessResult,
    audio_duration_sec,
    format_summary,
    main,
    parse_pacing,
    read_playlist,
    resolve_inputs,
    run_harness,
)
from atcaption_daemon.ipc.contract import decode_line
from atcaption_daemon.launch import SttStack

# pytest prepend import mode: sibling test modules are importable.
from test_ipc_server import ContractClient, wait_until
from test_runtime import FakeTranscriber

REPO_ROOT = Path(__file__).resolve().parents[3]
MODEL = REPO_ROOT / "releases" / "model" / "model-q8_0.gguf"
CRISPARS_BIN = REPO_ROOT / "models" / "crispasr" / "crispasr"
ASSETS = Path(__file__).resolve().parent / "assets" / "atc"

_TOK = lambda s: re.findall(r"[a-z0-9]+", s.lower())  # noqa: E731


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


class _FakeSupervisor:
    """SttStack.supervisor stand-in (the harness only calls .stop())."""

    pid = 0

    def stop(self) -> None:
        pass


def fake_stack(text: str = "Maintain two seven zero.", **kw) -> SttStack:
    return SttStack(
        supervisor=_FakeSupervisor(),
        transcriber=FakeTranscriber(text, **kw),
        on_server_down=lambda: True,
        version="test+fake",
    )


def speech_wav(path: Path, *, tone_sec: float = 0.8, lead: float = 0.3, tail: float = 0.5) -> Path:
    """A gate-openable clip: quiet lead, 0.8 s tone (RMS ≈ 0.35 ≫ 0.02),
    quiet tail longer than the 400 ms hangover → one clean utterance."""
    samples = [0] * int(lead * 16000) + list(sine_samples(tone_sec, amp=0.5)) + [0] * int(tail * 16000)
    return write_test_wav(path, samples)


def make_cfg(tmp_path: Path, inputs, **kw) -> HarnessConfig:
    return HarnessConfig(inputs=tuple(inputs), config_path=tmp_path / "settings.json", **kw)


# ---------------------------------------------------------------------------
# unit: pacing + inputs
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "expected"),
    [("fast", None), ("FAST", None), ("0", None), ("0x", None), ("1", 1.0),
     ("2.5", 2.5), ("3x", 3.0), ("0.5x", 0.5)],
)
def test_parse_pacing(raw: str, expected):
    assert parse_pacing(raw) == expected


@pytest.mark.parametrize("bad", ["-1", "abc", "fast2", "-2x"])
def test_parse_pacing_rejects(bad: str):
    with pytest.raises(HarnessError):
        parse_pacing(bad)


def test_resolve_inputs_file_dir_playlist(tmp_path: Path):
    d = tmp_path / "clips"
    d.mkdir()
    for name in ("b.wav", "A.wav", "c.wav"):
        write_test_wav(d / name, [0] * 1600)
    other = write_test_wav(tmp_path / "solo.wav", [0] * 1600)
    playlist = tmp_path / "session.txt"
    playlist.write_text(f"# flight session\n\n{d / 'b.wav'}\nclips/A.wav\n")

    assert resolve_inputs([other]) == [other]
    # directory: flat, sorted by name (case-sensitive byte order)
    assert resolve_inputs([d]) == [d / "A.wav", d / "b.wav", d / "c.wav"]
    # playlist: absolute entries kept, relative resolved against its directory
    assert resolve_inputs([playlist]) == [d / "b.wav", tmp_path / "clips" / "A.wav"]
    # mixed: order preserved, duplicates kept (a session may repeat a clip)
    assert resolve_inputs([other, d, playlist]) == [
        other,
        d / "A.wav", d / "b.wav", d / "c.wav",
        d / "b.wav", tmp_path / "clips" / "A.wav",
    ]
    # missing playlist entries fail early (before the STT stack boots)
    bad = tmp_path / "bad.txt"
    bad.write_text("nope.wav\n")
    with pytest.raises(HarnessError, match="not found"):
        resolve_inputs([bad])


def test_read_playlist_comments_and_paths(tmp_path: Path):
    a = write_test_wav(tmp_path / "a.wav", [0] * 100)
    sub = tmp_path / "sub"
    sub.mkdir()
    b = write_test_wav(sub / "b.wav", [0] * 100)
    pl = tmp_path / "list.m3u"
    pl.write_text(f"# comment\n\n{a}\nsub/b.wav\n")
    assert read_playlist(pl) == [a, tmp_path / "sub" / "b.wav"]
    empty = tmp_path / "empty.txt"
    empty.write_text("# nothing here\n\n")
    with pytest.raises(HarnessError):
        read_playlist(empty)


def test_resolve_inputs_errors(tmp_path: Path):
    with pytest.raises(HarnessError):
        resolve_inputs([])
    with pytest.raises(HarnessError, match="not found"):
        resolve_inputs([str(tmp_path / "missing.wav")])
    mp3 = tmp_path / "x.mp3"
    mp3.write_bytes(b"ID3")
    with pytest.raises(HarnessError, match="unsupported"):
        resolve_inputs([str(mp3)])
    empty_dir = tmp_path / "empty"
    empty_dir.mkdir()
    with pytest.raises(HarnessError, match="no .* files"):
        resolve_inputs([str(empty_dir)])


def test_audio_duration_sec(tmp_path: Path):
    p = write_test_wav(tmp_path / "a.wav", sine_samples(1.5, amp=0.1))
    assert audio_duration_sec([p]) == pytest.approx(1.5, abs=0.01)
    assert audio_duration_sec([tmp_path / "missing.wav"]) == 0.0


# ---------------------------------------------------------------------------
# e2e with the fake STT stack
# ---------------------------------------------------------------------------


def test_harness_fast_e2e(tmp_path: Path):
    wavs = [speech_wav(tmp_path / "a.wav"), speech_wav(tmp_path / "b.wav", tone_sec=1.0)]
    events = tmp_path / "out" / "events.jsonl"
    transcripts = tmp_path / "out" / "transcripts.jsonl"
    cfg = make_cfg(tmp_path, wavs, pacing=None, events_out=events, transcript_out=transcripts)
    stack = fake_stack()

    t0 = time.monotonic()
    res = run_harness(cfg, stack=stack)
    wall = time.monotonic() - t0

    assert res.clips == 2
    assert res.finals == 2
    assert res.errors == 0
    assert len(res.latency_ms) == 2
    assert wall < 5.0  # fast pacing: no wall-clock replay of ~2.6 s of audio
    assert len(stack.transcriber.calls) == 2

    # every event line is valid §7.1 wire format
    lines = events.read_text().splitlines()
    assert lines
    decoded = [decode_line(line) for line in lines]
    types = [f.TYPE for f in decoded]
    assert types.count("transcript.final") == 2
    assert "status" in types  # listening/transcribing badge transitions
    # the transcript log keeps only transcript.* frames (empty loading partial + final per utterance)
    tlines = transcripts.read_text().splitlines()
    tframes = [decode_line(l) for l in tlines]
    partials = [f for f in tframes if f.TYPE == "transcript.partial"]
    finals = [f for f in tframes if f.TYPE == "transcript.final"]
    assert len(partials) == 2 and all(f.text == "" for f in partials)
    assert len(finals) == 2
    assert {f.id for f in partials} == {f.id for f in finals}

    summary = format_summary(res, cfg)
    assert "2 final" in summary and "pacing fast" in summary


def test_harness_realtime_pacing(tmp_path: Path):
    # 0.3 lead + 0.8 tone + 0.5 tail = 1.6 s of audio at 1× → wall ≥ ~1.6 s
    wav = speech_wav(tmp_path / "a.wav", tail=0.7)
    cfg = make_cfg(tmp_path, [wav], pacing=1.0)
    res = run_harness(cfg, stack=fake_stack())
    assert res.finals == 1
    assert res.wall_sec >= 1.4, f"1× pacing should track wall clock (got {res.wall_sec:.2f}s)"


def test_harness_pads_reach_the_pipeline(tmp_path: Path):
    """§11.2 gate exercise: sub-squelch pads leave gating untouched (one
    utterance); pads ABOVE the squelch open the gate on the noise itself —
    the loud tail pad outlives the hangover and re-opens, giving two."""
    wav = speech_wav(tmp_path / "a.wav", tail=0.7)
    stack_quiet = fake_stack()
    res_quiet = run_harness(
        make_cfg(tmp_path, [wav], pacing=None, pad_sec=0.5, pad_noise_amp=0.005),
        stack=stack_quiet,
    )
    assert res_quiet.finals == 1
    quiet_bytes = stack_quiet.transcriber.calls[0][0]  # FakeTranscriber records len(pcm)

    stack_loud = fake_stack()
    res_loud = run_harness(
        make_cfg(tmp_path, [wav], pacing=None, pad_sec=0.5, pad_noise_amp=0.5),
        stack=stack_loud,
    )
    # stream: 0.5 loud + 0.3 quiet + 0.8 tone + 0.7 quiet + 0.5 loud.
    # Gate opens on the lead pad; the 0.7 s quiet tail closes it after the
    # 0.55 s hangover (before the tail pad); the 0.5 s loud tail pad then
    # re-opens and is flushed at end of stream → exactly 2 utterances
    # (deterministic: the gate counts frames, not wall clock).
    assert res_loud.finals == 2
    loud_first = stack_loud.transcriber.calls[0][0]
    assert loud_first > quiet_bytes  # the noise pads made it into the segment


def test_harness_queue_drops_are_counted(tmp_path: Path):
    """queue_maxsize=1 cannot hold a fast-paced batch: the runtime drops
    oldest-first; the harness must count every drop (and strict mode fails
    on them). Accounted-for invariant: drops + finals == submitted segments."""
    wavs = [speech_wav(tmp_path / f"c{i}.wav") for i in range(4)]
    block = threading.Event()
    stack = fake_stack(block=block)
    cfg = make_cfg(tmp_path, wavs, pacing=None, queue_maxsize=1)

    box: dict = {}

    def run() -> None:
        box["res"] = run_harness(cfg, stack=stack)

    t = threading.Thread(target=run, daemon=True)
    t.start()
    assert wait_until(lambda: len(stack.transcriber.calls) >= 1, timeout=15)
    block.set()
    t.join(timeout=15)
    assert not t.is_alive()

    res = box["res"]
    assert res.finals < 4, "queue_maxsize=1 should not carry the whole batch"
    assert res.drops >= 1
    assert res.drops + res.finals == 4  # one in-flight + queued + dropped = all four


def test_harness_socket_mode(tmp_path: Path):
    """``--socket`` serves the live contract: state push on connect, then the
    final once the (blocked) transcriber is released."""
    sock_dir = Path(tempfile.mkdtemp(prefix="atc-", dir="/tmp"))
    try:
        sock = sock_dir / "harness.sock"
        wav = speech_wav(tmp_path / "a.wav", tail=0.7)
        stack = fake_stack(block=threading.Event())
        cfg = make_cfg(tmp_path, [wav], pacing=None, socket_path=sock)

        box: dict = {}

        def run() -> None:
            box["res"] = run_harness(cfg, stack=stack)

        t = threading.Thread(target=run, daemon=True)
        t.start()
        assert wait_until(lambda: sock.exists(), timeout=15), "socket never appeared"

        client = ContractClient(sock, timeout=15)
        first = client.read_frame(timeout=15)
        assert first.TYPE == "state"  # snapshot pushed on connect

        # capture finished; the worker is parked inside transcribe() → the run
        # stays alive (queue drained but worker busy). Release it.
        assert wait_until(lambda: len(stack.transcriber.calls) >= 1, timeout=15)
        stack.transcriber._block.set()

        frames = []
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            f = client.read_frame(timeout=15)
            frames.append(f)
            if f.TYPE == "transcript.final":
                break
        assert any(f.TYPE == "transcript.final" for f in frames)
        client.close()

        t.join(timeout=15)
        assert not t.is_alive()
        assert box["res"].finals == 1
    finally:
        shutil.rmtree(sock_dir, ignore_errors=True)


def test_main_strict_and_cli_errors(tmp_path: Path, monkeypatch):
    wav = speech_wav(tmp_path / "a.wav", tail=0.7)
    calls: list[HarnessConfig] = []

    def fake_run(cfg: HarnessConfig, **kw) -> HarnessResult:
        calls.append(cfg)
        return HarnessResult(clips=1, audio_sec=1.6, pacing=None, finals=1,
                             frames=3, errors=cfg_strict_errors[0])

    cfg_strict_errors = [0]
    monkeypatch.setattr("atcaption_daemon.harness.run_harness", fake_run)

    # clean run → 0
    assert main([str(wav), "--pacing", "fast", "--config", str(tmp_path / "s.json"),
                 "--log-level", "error"]) == 0
    assert calls[-1].pacing is None and calls[-1].config_path == tmp_path / "s.json"

    # error frames + --strict → 1; without --strict → 0
    cfg_strict_errors[0] = 1
    assert main([str(wav), "--config", str(tmp_path / "s.json"), "--strict",
                 "--log-level", "error"]) == 1
    assert main([str(wav), "--config", str(tmp_path / "s.json"), "--log-level", "error"]) == 0

    # bad pacing / missing input → 2 (before any stack build)
    assert main([str(wav), "--pacing", "abc"]) == 2
    assert main([str(tmp_path / "missing.wav")]) == 2

    # --version
    assert main(["--version"]) == 0


# ---------------------------------------------------------------------------
# e2e with the REAL stack over the committed assets (P2.1 done-when)
# ---------------------------------------------------------------------------


requires_real_stack = pytest.mark.skipif(
    not (MODEL.is_file() and CRISPARS_BIN.is_file()),
    reason="crispasr binary or model not present (CI)",
)


@requires_real_stack
def test_harness_real_model_over_committed_assets(tmp_path: Path):
    """The done-when, on committed material: the 10 assets run headless at
    fast pace; every final matches the manifest's deterministic baseline."""
    manifest = json.loads((ASSETS / "manifest.json").read_text())
    transcripts = tmp_path / "transcripts.jsonl"
    rc = main([
        str(ASSETS),
        "--pacing", "fast",
        "--config", str(tmp_path / "settings.json"),
        "--transcript-out", str(transcripts),
        "--log-level", "warning",
        "--strict",
    ])
    assert rc == 0

    finals = [decode_line(l) for l in transcripts.read_text().splitlines()]
    finals = [f for f in finals if f.TYPE == "transcript.final"]
    assert len(finals) == len(manifest["assets"]) == 10

    # Match each final to a manifest baseline by token sequence (frames carry
    # no filename; every baseline text is unique). process_final normalizes
    # case/punctuation, so compare alphanumeric tokens.
    remaining = {a["file"]: _TOK(a["expected_text"]) for a in manifest["assets"]}
    for f in finals:
        got = _TOK(f.text)
        match = next((name for name, toks in remaining.items() if toks == got), None)
        assert match is not None, f"no manifest baseline for: {f.text!r}"
        del remaining[match]
        assert f.latency_ms is not None and f.latency_ms >= 0
    assert not remaining


def test_harness_rejects_nonfinite_pacing_and_pads(tmp_path: Path):
    from atcaption_daemon.harness import HarnessError, parse_pacing

    for bad in ("nan", "inf", "-inf"):
        with pytest.raises(HarnessError):
            parse_pacing(bad)
    wav = speech_wav(tmp_path / "a.wav", tail=0.7)
    assert main([str(wav), "--pad-sec", "nan"]) == 2
    assert main([str(wav), "--gap-sec", "inf"]) == 2