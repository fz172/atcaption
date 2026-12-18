"""Tests for `atcaption-train transcribe` default latest-release pipeline."""

from __future__ import annotations

import csv
import json
from pathlib import Path
from unittest.mock import patch

import pytest

from training.cli import build_parser
from training.draft_pipeline import (
    TrainingAdsbIndex,
    TrainingHotwordResolver,
    resolve_latest_released_model,
    run_crispasr_draft_transcription,
)


def test_resolve_latest_released_model_from_repo_and_synthetic(tmp_path):
    # Real repo releases/model/ resolves dynamically
    model_path, model_id, tmode = resolve_latest_released_model()
    assert model_path.is_file()
    assert model_path.name.endswith(".gguf")
    assert model_id
    assert tmode in ("clean", "verbatim")

    # Synthetic v9 release promoted under releases/model/ automatically wins
    rel = tmp_path / "releases" / "model"
    rel.mkdir(parents=True)
    gguf = rel / "model-q8_0.gguf"
    gguf.write_bytes(b"gguf")
    (rel / "train_summary.json").write_text(
        json.dumps(
            {
                "config": {"out_dir": "models/runs/atc_v9_cohere"},
                "artifacts": {"gguf_quant": "models/runs/atc_v9_cohere/model-q8_0.gguf"},
                "transcript_mode": "clean",
            }
        ),
        encoding="utf-8",
    )
    (tmp_path / "config").mkdir()
    (tmp_path / "pyproject.toml").write_text("[project]\nname='x'\n", encoding="utf-8")

    p2, mid2, tm2 = resolve_latest_released_model(repo_root=tmp_path)
    assert p2 == gguf
    assert mid2 == "atc_v9_cohere"
    assert tm2 == "clean"


def test_training_hotword_resolver_and_adsb_lookup(tmp_path):
    cfg = tmp_path / "config"
    cfg.mkdir()
    (cfg / "atc_hotwords.txt").write_text("roger\nrunway^2.0\n", encoding="utf-8")
    (cfg / "aircraft_airlines_hotwords.txt").write_text("Cessna 172\nSouthwest\n", encoding="utf-8")
    (cfg / "airport_coords.csv").write_text(
        "ident,name,spoken_name,type,municipality,lat,lon\n"
        "KPAO,Palo Alto Airport,Palo Alto,small_airport,Palo Alto,37.4611,-122.115\n"
        "KSQL,San Carlos Airport,San Carlos,small_airport,San Carlos,37.5119,-122.2494\n",
        encoding="utf-8",
    )
    (cfg / "airport_runways.csv").write_text("ident,runways\nKPAO,13|31\n", encoding="utf-8")
    (cfg / "airport_frequencies.csv").write_text("ident,frequencies\nKPAO,118.6|125.0\n", encoding="utf-8")
    (cfg / "airport_taxiways.csv").write_text("ident,taxiways\nKPAO,Y|Y1|Y2|Z\n", encoding="utf-8")

    res = TrainingHotwordResolver(cfg).resolve("KPAO")
    assert res.active_airport == "Palo Alto"
    assert res.active_runways == ("13", "31")
    assert res.active_frequencies == ("118.6", "125.0")
    assert res.active_taxiways == ("Y", "Y1", "Y2", "Z")
    assert "runway^2.0" in res.hotwords  # ^N boost suffixes pass through
    assert "Cessna 172" in res.hotwords
    assert "Palo Alto" in res.hotwords

    adsb_path = tmp_path / "adsb.json"
    adsb_path.write_text(
        json.dumps(
            {
                "aircraft": [
                    {
                        "reg": "N5200Z",
                        "flights": ["N5200Z"],
                        "points": [[1796662800.0, 37.4611, -122.1150, 500, 0.1]],
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    idx = TrainingAdsbIndex([adsb_path])
    assert idx.active_callsigns(t_center=1796662810.0, lat=37.4611, lon=-122.1150) == ("N5200Z",)


def test_training_cli_transcribe_defaults_to_latest_crispasr(tmp_path):
    parser = build_parser()
    manifest = tmp_path / "segments_manifest.csv"
    manifest.write_text("clip_id,wav_path\n", encoding="utf-8")
    args = parser.parse_args(["transcribe", "--manifest", str(manifest)])
    assert args.backend == "crispasr"
    assert args.model is None

    with patch("training.draft_pipeline.run_crispasr_draft_transcription", return_value=manifest) as mock_run:
        args.func(args)
    assert mock_run.called
    kw = mock_run.call_args.kwargs
    assert kw["model"] is None
    assert kw["post_format"] == "training"
    assert kw["use_hotwords"] is True
    assert kw["beam_size"] == 1

    # Non-crispasr backends still require --model
    bad_args = parser.parse_args(["transcribe", "--manifest", str(manifest), "--backend", "faster-whisper"])
    with pytest.raises(ValueError, match="--model is required"):
        bad_args.func(bad_args)


def test_run_crispasr_draft_transcription_training_format_end_to_end(tmp_path):
    # Minimal config
    cfg = tmp_path / "config"
    cfg.mkdir()
    (cfg / "atc_hotwords.txt").write_text("Palo Alto\n", encoding="utf-8")
    (cfg / "aircraft_airlines_hotwords.txt").write_text("Southwest\n", encoding="utf-8")
    (cfg / "airport_coords.csv").write_text(
        "ident,name,spoken_name,type,municipality,lat,lon\n"
        "KPAO,Palo Alto Airport,Palo Alto,small_airport,Palo Alto,37.4611,-122.115\n",
        encoding="utf-8",
    )
    (cfg / "airport_runways.csv").write_text("ident,runways\nKPAO,13|31\n", encoding="utf-8")
    (cfg / "airport_frequencies.csv").write_text("ident,frequencies\nKPAO,118.6\n", encoding="utf-8")
    (cfg / "airport_taxiways.csv").write_text("ident,taxiways\nKPAO,Y|Y1|Y2|Z\n", encoding="utf-8")

    # Synthetic model release
    rel = tmp_path / "releases" / "model"
    rel.mkdir(parents=True)
    model_file = rel / "model-q8_0.gguf"
    model_file.write_bytes(b"gguf")

    wav_dir = tmp_path / "wavs"
    wav_dir.mkdir()
    (wav_dir / "c1.wav").write_bytes(b"RIFF")
    manifest = tmp_path / "segments_manifest.csv"
    manifest.write_text(
        "clip_id,wav_path,source_file,airport,facility,recording_date,utc_time,start_ms,end_ms,duration_sec\n"
        "c1,wavs/c1.wav,KPAO.mp3,KPAO,Twr,2026-12-07,1700Z,1000,5000,4.0\n",
        encoding="utf-8",
    )

    class FakeClient:
        def __init__(self, *args, **kwargs):
            self.seen_hotwords = ()

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return None

        def transcribe_wav(self, wav_path, *, hotwords=(), hotwords_boost=None):
            self.seen_hotwords = hotwords
            # Exercises taxiway_validator + runway + frequency + altitude + spoken NATO kept uncompacted + 4-digit altimeter
            return (
                "palo alto november 4 sierra papa taxi via zulu x-ray 2 altimeter 3018 climb 5000",
                0.05,
                4.0,
                False,
            )

    out_csv = tmp_path / "out.csv"
    out = run_crispasr_draft_transcription(
        manifest,
        model=model_file,
        out=out_csv,
        config_dir=cfg,
        post_format="training",
        client_factory=FakeClient,
    )
    assert out == out_csv
    with open(out_csv, newline="", encoding="utf-8") as f:
        rows = list(csv.DictReader(f))
    assert len(rows) == 1
    norm = rows[0]["normalized_transcription"]
    # Training format: NO N4SP compaction, NO altimeter 30.18 dot, WITH taxiway Y2 repair & 5,000 formatting
    assert "November 4 Sierra Papa" in norm
    assert "N4SP" not in norm
    assert "altimeter 3018" in norm
    assert "30.18" not in norm
    assert "Yankee 2" in norm
    assert "5,000" in norm


def test_crispasr_server_client_does_not_deadlock_on_large_stderr(tmp_path):
    """Server writing >128 KB to stderr must not deadlock (macOS pipe buffer is 64 KB)."""
    import stat
    import sys
    import wave

    from training.draft_pipeline import CrispAsrServerClient

    fake_bin = tmp_path / "fake_crispasr"
    fake_bin.write_text(
        f"#!{sys.executable}\n"
        "import http.server, json, sys\n"
        "port = int(sys.argv[sys.argv.index('--port') + 1])\n"
        "if 'crash' in sys.argv:\n"
        "    sys.stderr.write('boom-startup-error\\n')\n"
        "    sys.stderr.flush()\n"
        "    sys.exit(2)\n"
        "sys.stderr.write('S' * 40000 + '\\n')\n"
        "sys.stderr.flush()\n"
        "class H(http.server.BaseHTTPRequestHandler):\n"
        "    def log_message(self, *a): pass\n"
        "    def do_GET(self):\n"
        "        body = json.dumps({'status': 'ok'}).encode()\n"
        "        self.send_response(200); self.send_header('Content-Length', str(len(body))); self.end_headers(); self.wfile.write(body)\n"
        "    def do_POST(self):\n"
        "        n = int(self.headers.get('Content-Length', '0'))\n"
        "        self.rfile.read(n)\n"
        "        sys.stderr.write('X' * 16000 + '\\n')\n"
        "        sys.stderr.flush()\n"
        "        body = json.dumps({'text': 'roger', 'duration': 1.0}).encode()\n"
        "        self.send_response(200); self.send_header('Content-Length', str(len(body))); self.end_headers(); self.wfile.write(body)\n"
        "http.server.HTTPServer(('127.0.0.1', port), H).serve_forever()\n",
        encoding="utf-8",
    )
    fake_bin.chmod(fake_bin.stat().st_mode | stat.S_IEXEC)

    model = tmp_path / "m.gguf"
    model.write_bytes(b"gguf")
    wav = tmp_path / "clip.wav"
    with wave.open(str(wav), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(16000)
        wf.writeframes(b"\x00\x00" * 16000)

    # 10 requests * 16 KB + 40 KB startup = 200 KB stderr (> 3x 64 KB macOS pipe buffer)
    with CrispAsrServerClient(model, binary=fake_bin, timeout_sec=5.0) as client:
        for _ in range(10):
            text, _lat, _dur, _trunc = client.transcribe_wav(wav)
            assert text == "roger"
    assert client._stderr_file is None

    # Early-exit stderr is still captured cleanly in RuntimeError
    with pytest.raises(RuntimeError, match="boom-startup-error"):
        with CrispAsrServerClient(model, binary=fake_bin, language="crash", timeout_sec=5.0):
            pass
