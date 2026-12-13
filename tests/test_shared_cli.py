"""Smoke tests for shared `atcaption.cli` (Bug #1 regression)."""

from __future__ import annotations

from unittest.mock import patch

from atcaption.cli import build_parser


def test_atcaption_transcribe_cli_accepts_transcript_mode_and_has_no_compute_type_crash(tmp_path):
    parser = build_parser()
    manifest = tmp_path / "segments_manifest.csv"
    manifest.write_text("clip_id,wav_path\n", encoding="utf-8")
    args = parser.parse_args([
        "transcribe",
        "--backend", "crispasr",
        "--model", "model.gguf",
        "--manifest", str(manifest),
        "--transcript-mode", "clean",
    ])
    assert args.transcript_mode == "clean"

    captured: dict = {}

    def fake_run(m, backend, model, *, make_transcriber, **kw):
        captured["kwargs"] = kw
        with patch("atcaption.cli.create_transcriber") as mock_ct:
            make_transcriber()
            captured["ct_kwargs"] = mock_ct.call_args.kwargs
        return manifest

    with patch("atcaption.cli.run_manifest_transcription", side_effect=fake_run):
        args.func(args)

    assert captured["ct_kwargs"]["transcript_mode"] == "clean"
    assert "compute_type" not in captured["ct_kwargs"]
