"""Tests for CrispASR backend hotword normalization.

The CrispASR runtime biases on EVERY non-empty line of ``--hotwords-file`` —
including ``#`` comment lines, whose fragments enter the trie and measurably
flip borderline clips. The backend must therefore strip comments/blank lines
before handing files to the runtime, matching the Pi daemon's hotword stack
(``frontend/daemon/.../hotwords/stack.py``) and the training draft pipeline.
"""

from __future__ import annotations

import subprocess
import wave
from pathlib import Path

import pytest

from atcaption.transcribers import crispasr_backend as cb


def _write_hotwords(path: Path, lines: list[str]) -> Path:
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


class TestHotwordPhases:
    def test_strips_comments_and_blanks_preserves_order_and_duplicates(self, tmp_path):
        f = _write_hotwords(
            tmp_path / "hw.txt",
            [
                "# Generic US FAA / CTAF hotword vocabulary.",
                "#",
                "   # indented comment",
                "",
                "Roger",
                "runway 31",
                "",
                "Roger",  # duplicate intentionally preserved (double-boost semantics)
                "  Padded phrase  ",
                "San Martin^4.0",  # per-phrase boost suffix preserved (runtime endpoint bonus)
            ],
        )
        assert cb._hotword_phrases(f) == [
            "Roger",
            "runway 31",
            "Roger",
            "Padded phrase",
            "San Martin^4.0",
        ]

    def test_empty_file(self, tmp_path):
        f = _write_hotwords(tmp_path / "hw.txt", ["# only a comment", ""])
        assert cb._hotword_phrases(f) == []


def _make_env(tmp_path: Path, model_name: str = "m.gguf") -> dict:
    """Dummy binary + model + a real minimal WAV (stdlib only, no deps)."""
    binary = tmp_path / "crispasr"
    binary.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    binary.chmod(0o755)
    model = tmp_path / model_name
    model.write_bytes(b"gguf")
    wav = tmp_path / "clip.wav"
    with wave.open(str(wav), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(16000)
        wf.writeframes(b"\x00\x00" * 8000)  # 0.5 s
    return {"binary": str(binary), "model": str(model), "wav": wav}


def _capture_run(monkeypatch, tmp_path):
    """Patch subprocess.run; return a recorder capturing cmd + payload contents.

    The combined hotwords file lives in a TemporaryDirectory that is gone by
    the time ``transcribe()`` returns, so its contents are snapshotted here
    (while the run is still "in flight").
    """
    captured: dict = {}

    def fake_run(cmd, **kwargs):
        captured["cmd"] = cmd
        if "--hotwords-file" in cmd:
            hw_path = Path(cmd[cmd.index("--hotwords-file") + 1])
            captured["hotwords_file_content"] = hw_path.read_text(encoding="utf-8")
        of = Path(cmd[cmd.index("-of") + 1])
        of.with_suffix(".txt").write_text("roger.", encoding="utf-8")
        return subprocess.CompletedProcess(
            cmd, 0, stdout="transcribed 0.5s audio in 0.05s", stderr=""
        )

    monkeypatch.setattr(cb.subprocess, "run", fake_run)
    return captured


def _backend(tmp_path, monkeypatch, **kwargs) -> cb.CrispAsrTranscriber:
    env = _make_env(tmp_path)
    kwargs.setdefault("binary", env["binary"])
    kwargs.setdefault("model", env["model"])
    return cb.CrispAsrTranscriber(**kwargs)


class TestBackendPayload:
    def test_single_file_comments_stripped(self, tmp_path, monkeypatch):
        hw = _write_hotwords(
            tmp_path / "hw.txt",
            ["# header comment", "Roger", "", "# another", "Mayday"],
        )
        captured = _capture_run(monkeypatch, tmp_path)
        env = _make_env(tmp_path)
        t = cb.CrispAsrTranscriber(binary=env["binary"], model=env["model"], hotwords_file=hw)
        t.transcribe(env["wav"])
        cmd = captured["cmd"]
        assert cmd.count("--hotwords-file") == 1
        assert captured["hotwords_file_content"].splitlines() == ["Roger", "Mayday"]

    def test_multi_file_combined_in_order_comments_stripped(self, tmp_path, monkeypatch):
        f1 = _write_hotwords(tmp_path / "atc.txt", ["# ATC base", "Roger", "Wilco"])
        f2 = _write_hotwords(tmp_path / "air.txt", ["# airlines", "Cessna 172", "Southwest"])
        captured = _capture_run(monkeypatch, tmp_path)
        env = _make_env(tmp_path)
        t = cb.CrispAsrTranscriber(
            binary=env["binary"], model=env["model"], hotwords_files=[f1, f2]
        )
        t.transcribe(env["wav"])
        assert captured["hotwords_file_content"].splitlines() == [
            "Roger", "Wilco", "Cessna 172", "Southwest"
        ]

    def test_real_config_files_contain_no_comment_lines(self, tmp_path, monkeypatch):
        """The shipped config/ vocabularies normalize to non-empty clean sets."""
        repo_root = Path(cb.__file__).resolve().parents[3]
        atc = repo_root / "config" / "atc_hotwords.txt"
        air = repo_root / "config" / "aircraft_airlines_hotwords.txt"
        if not (atc.is_file() and air.is_file()):
            pytest.skip("config vocabularies not present")
        captured = _capture_run(monkeypatch, tmp_path)
        env = _make_env(tmp_path)
        t = cb.CrispAsrTranscriber(
            binary=env["binary"], model=env["model"], hotwords_files=[atc, air]
        )
        t.transcribe(env["wav"])
        lines = captured["hotwords_file_content"].splitlines()
        assert lines and all(not l.startswith("#") and l.strip() for l in lines)
        assert len(lines) == len(cb._hotword_phrases(atc)) + len(cb._hotword_phrases(air))

    def test_inline_hotwords_list_filters_empties(self, tmp_path, monkeypatch):
        captured = _capture_run(monkeypatch, tmp_path)
        env = _make_env(tmp_path)
        t = cb.CrispAsrTranscriber(
            binary=env["binary"], model=env["model"], hotwords=["Roger", "", "  ", "Mayday"]
        )
        t.transcribe(env["wav"])
        cmd = captured["cmd"]
        assert cmd[cmd.index("--hotwords") + 1] == "Roger,Mayday"
        assert "--hotwords-file" not in cmd

    def test_empty_inline_list_sends_no_flag(self, tmp_path, monkeypatch):
        captured = _capture_run(monkeypatch, tmp_path)
        env = _make_env(tmp_path)
        t = cb.CrispAsrTranscriber(binary=env["binary"], model=env["model"], hotwords=["", " "])
        t.transcribe(env["wav"])
        cmd = captured["cmd"]
        assert "--hotwords" not in cmd
        assert "--hotwords-file" not in cmd

    def test_no_hotwords_sends_no_flags(self, tmp_path, monkeypatch):
        captured = _capture_run(monkeypatch, tmp_path)
        env = _make_env(tmp_path)
        t = cb.CrispAsrTranscriber(binary=env["binary"], model=env["model"])
        t.transcribe(env["wav"])
        cmd = captured["cmd"]
        assert "--hotwords" not in cmd
        assert "--hotwords-file" not in cmd
