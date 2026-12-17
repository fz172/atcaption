"""Tests for historical ADS-B fetching (`training.adsb` + `atcaption-train fetch-adsb`)."""

from __future__ import annotations

import csv
import gzip
import io
import json
import tarfile
import wave
from pathlib import Path
from unittest.mock import patch

import pytest

from training.adsb import (
    SpacetimeBox,
    boxes_from_manifest,
    boxes_from_query,
    dates_for_window,
    extract_traces_from_stream,
    fetch_adsb_for_boxes,
    iso_utc,
    merge_aircraft,
    parse_utc_timestamp,
    resolve_airport_coords,
)
from training.cli import build_parser
from training.draft_pipeline import TrainingAdsbIndex, run_crispasr_draft_transcription


def _write_test_config(tmp_path: Path) -> Path:
    cfg = tmp_path / "config"
    cfg.mkdir(exist_ok=True)
    (cfg / "atc_hotwords.txt").write_text("roger\nPalo Alto\n", encoding="utf-8")
    (cfg / "aircraft_airlines_hotwords.txt").write_text("Cessna 172\n", encoding="utf-8")
    (cfg / "airport_coords.csv").write_text(
        "ident,name,spoken_name,type,municipality,lat,lon\n"
        "KPAO,Palo Alto Airport,Palo Alto,small_airport,Palo Alto,37.4611,-122.1150\n"
        "E16,San Martin Airport,San Martin,small_airport,San Martin,37.0816,-121.5970\n"
        "KSQL,San Carlos Airport,San Carlos,small_airport,San Carlos,37.5119,-122.2494\n",
        encoding="utf-8",
    )
    (cfg / "airport_runways.csv").write_text("ident,runways\nKPAO,13|31\nE16,14|32\n", encoding="utf-8")
    (cfg / "airport_frequencies.csv").write_text("ident,frequencies\nKPAO,118.6\n", encoding="utf-8")
    (cfg / "airport_taxiways.csv").write_text("ident,taxiways\nKPAO,Y|Y1|Z\n", encoding="utf-8")
    return cfg


def _make_readsb_tar(traces: dict[str, tuple[dict, bool]]) -> bytes:
    """Build an in-memory tar containing gzipped or plain readsb trace JSON files."""
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tf:
        for member_name, (payload, compress) in traces.items():
            raw = json.dumps(payload).encode("utf-8")
            if compress:
                raw = gzip.compress(raw)
            info = tarfile.TarInfo(name=member_name)
            info.size = len(raw)
            tf.addfile(info, io.BytesIO(raw))
    return buf.getvalue()


def test_parse_utc_timestamp_and_dates_for_window():
    t_z = parse_utc_timestamp("2026-12-11T18:30:00Z")
    t_naive = parse_utc_timestamp("2026-12-11 18:30:00")
    t_offset = parse_utc_timestamp("2026-12-11T10:30:00-08:00")
    assert t_z == t_naive == t_offset
    assert iso_utc(t_z) == "2026-12-11T18:30:00Z"
    assert dates_for_window(
        parse_utc_timestamp("2026-12-11T23:50:00Z"),
        parse_utc_timestamp("2026-12-12T00:15:00Z"),
    ) == ["2026-12-11", "2026-12-12"]

    with pytest.raises(ValueError):
        parse_utc_timestamp("2026-12-11")
    with pytest.raises(ValueError):
        parse_utc_timestamp("")


def test_resolve_airport_coords_variants(tmp_path):
    cfg = _write_test_config(tmp_path)
    assert resolve_airport_coords("KPAO", config_dir=cfg) == ("KPAO", 37.4611, -122.1150)
    assert resolve_airport_coords("pao", config_dir=cfg) == ("KPAO", 37.4611, -122.1150)
    assert resolve_airport_coords("KE16", config_dir=cfg) == ("E16", 37.0816, -121.5970)
    with pytest.raises(ValueError, match="not found"):
        resolve_airport_coords("KZZZ", config_dir=cfg)


def test_boxes_from_query_airports_latlon_and_audio(tmp_path):
    cfg = _write_test_config(tmp_path)

    # Multi-airport + explicit start/duration
    boxes = boxes_from_query(
        airports=["KPAO", "E16"],
        utc_start="2026-12-11T18:00:00Z",
        duration_min=30.0,
        radius_nm=15.0,
        pad_min=5.0,
        config_dir=cfg,
    )
    assert [b.label for b in boxes] == ["KPAO", "E16"]
    assert iso_utc(boxes[0].t_start) == "2026-12-11T17:55:00Z"
    assert iso_utc(boxes[0].t_end) == "2026-12-11T18:35:00Z"
    assert boxes[0].radius_nm == 15.0

    # Lat/lon query
    ll_boxes = boxes_from_query(
        lat=37.46,
        lon=-122.11,
        utc_start="2026-12-11T18:00:00Z",
        utc_end="2026-12-11T18:30:00Z",
        pad_min=0.0,
        max_alt_ft=0,
        config_dir=cfg,
    )
    assert len(ll_boxes) == 1
    assert ll_boxes[0].max_alt_ft is None

    # LiveATC-named WAV file auto-infers airport, utc_start, and WAV duration (120 s)
    wav_path = tmp_path / "KPAO2-Twr-Dec-07-2026-1600Z.wav"
    with wave.open(str(wav_path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(16000)
        wf.writeframes(b"\x00\x00" * (16000 * 120))
    wav_boxes = boxes_from_query(audio=wav_path, pad_min=0.0, config_dir=cfg)
    assert len(wav_boxes) == 1
    assert wav_boxes[0].label == "KPAO"
    assert iso_utc(wav_boxes[0].t_start) == "2026-12-07T16:00:00Z"
    assert iso_utc(wav_boxes[0].t_end) == "2026-12-07T16:02:00Z"

    with pytest.raises(ValueError, match="together"):
        boxes_from_query(lat=37.0, utc_start="2026-12-11T18:00:00Z", config_dir=cfg)
    with pytest.raises(ValueError, match="not both"):
        boxes_from_query(airports=["KPAO"], lat=37.0, lon=-122.0, utc_start="2026-12-11T18:00:00Z", config_dir=cfg)


def test_boxes_from_manifest_grouping_and_cockpit_fallbacks(tmp_path):
    cfg = _write_test_config(tmp_path)
    manifest = tmp_path / "segments_manifest.csv"
    manifest.write_text(
        "clip_id,wav_path,source_file,airport,facility,recording_date,utc_time,start_ms,end_ms,duration_sec\n"
        "c1,wavs/c1.wav,KPAO2-Dec-11-2026-1800Z.mp3,KPAO,Twr,2026-12-11,1800Z,60000,70000,10.0\n"
        "c2,wavs/c2.wav,KPAO2-Dec-11-2026-1800Z.mp3,KPAO,Twr,2026-12-11,1800Z,120000,125000,5.0\n"
        "c3,wavs/c3.wav,261212_1042.wav,UNKNOWN,UNKNOWN,UNKNOWN,UNKNOWN,64556,68148,3.59\n",
        encoding="utf-8",
    )

    # Without fallback flags: cockpit row warns & is skipped, KPAO grouped cleanly
    boxes, warnings = boxes_from_manifest(manifest, config_dir=cfg, pad_min=5.0)
    assert len(boxes) == 1
    assert boxes[0].label == "KPAO@2026-12-11"
    assert iso_utc(boxes[0].t_start) == "2026-12-11T17:56:00Z"
    assert iso_utc(boxes[0].t_end) == "2026-12-11T18:07:05Z"
    assert len(warnings) == 1
    assert "261212_1042.wav" in warnings[0]

    # With fallback flags: cockpit row forms E16@2026-12-12 box
    boxes2, warnings2 = boxes_from_manifest(
        manifest,
        config_dir=cfg,
        default_airport="KE16",
        default_utc_start="2026-12-12T18:42:00Z",
        pad_min=0.0,
    )
    assert warnings2 == []
    assert [b.label for b in boxes2] == ["E16@2026-12-12", "KPAO@2026-12-11"]


def test_extract_traces_filtering_and_merge(tmp_path):
    t0 = parse_utc_timestamp("2026-12-11T18:30:00Z")
    box_kpao = SpacetimeBox("KPAO", 37.4611, -122.1150, 10.0, t0 - 60, t0 + 600, max_alt_ft=18000)
    box_e16 = SpacetimeBox("E16", 37.0816, -121.5970, 10.0, t0 - 60, t0 + 600, max_alt_ft=18000)

    tar_bytes = _make_readsb_tar(
        {
            # 1. Valid GA traffic near KPAO (gzipped)
            "traces/ab/a12345.json": (
                {
                    "icao": "a12345",
                    "r": "N172EL",
                    "t": "C172",
                    "flight": "N172EL  ",
                    "timestamp": t0,
                    "trace": [
                        [0.0, 37.4620, -122.1140, "ground", None, None, None, None, {"flight": "N172EL"}],
                        [20.0, 37.4650, -122.1100, 1200],
                    ],
                },
                True,
            ),
            # 2. High-altitude Class A jet (FL350 > 18000 ft -> dropped)
            "traces/ab/a99999.json": (
                {
                    "icao": "a99999",
                    "r": "N800AA",
                    "flight": "UAL800",
                    "timestamp": t0,
                    "trace": [[10.0, 37.4611, -122.1150, 35000]],
                },
                True,
            ),
            # 3. Anonymous target with no flight & no reg -> dropped
            "traces/cd/c00001.json": (
                {
                    "icao": "c00001",
                    "timestamp": t0,
                    "trace": [[10.0, 37.4611, -122.1150, 1500]],
                },
                False,
            ),
            # 4. Traffic outside time window -> dropped
            "traces/cd/d22222.json": (
                {
                    "icao": "d22222",
                    "r": "N222AB",
                    "timestamp": t0 - 3600,
                    "trace": [[0.0, 37.4611, -122.1150, 1500]],
                },
                False,
            ),
            # 5. Traffic near E16 (plain JSON, proves single-stream multi-box)
            "traces/ef/e55555.json": (
                {
                    "icao": "e55555",
                    "r": "N555SP",
                    "timestamp": t0,
                    "trace": [[30.0, 37.0820, -121.5960, 850]],
                },
                False,
            ),
            # Non-trace metadata file should be ignored
            "heatmap/meta.json": ({"ignored": True}, False),
        }
    )

    acs, scanned, errs = extract_traces_from_stream(
        io.BytesIO(tar_bytes),
        [box_kpao, box_e16],
        sample_interval_sec=15.0,
        progress_every=0,
    )
    assert scanned == 5
    assert errs == 0
    assert {a["reg"] for a in acs} == {"N172EL", "N555SP"}

    # With max_alt_ft disabled (None), FL350 jet is preserved
    box_center = SpacetimeBox("ZOA", 37.4611, -122.1150, 10.0, t0 - 60, t0 + 600, max_alt_ft=None)
    acs_hi, _, _ = extract_traces_from_stream(io.BytesIO(tar_bytes), [box_center], progress_every=0)
    assert {a["reg"] for a in acs_hi} == {"N172EL", "N800AA"}

    # merge_aircraft deduplicates overlapping records cleanly
    merged = merge_aircraft([*acs, *acs])
    assert len(merged) == 2
    n172 = next(a for a in merged if a["reg"] == "N172EL")
    assert len(n172["points"]) == 2
    assert n172["points"][0][3] == "ground"


def test_fetch_adsb_end_to_end_into_training_transcribe(tmp_path):
    cfg = _write_test_config(tmp_path)
    t0 = parse_utc_timestamp("2026-12-12T18:42:00Z")
    tar_bytes = _make_readsb_tar(
        {
            "traces/ab/a77777.json": (
                {
                    "icao": "a77777",
                    "r": "N172EL",
                    "flight": "N172EL",
                    "timestamp": t0,
                    "trace": [[5.0, 37.0816, -121.5970, 900]],
                },
                True,
            ),
        }
    )

    class _FakeProc:
        def __init__(self, data: bytes) -> None:
            self.stdout = io.BytesIO(data)
            self.stderr = io.BytesIO(b"")

        def wait(self) -> int:
            return 0

    adsb_out = tmp_path / "adsb_e16.json"
    box = SpacetimeBox("E16", 37.0816, -121.5970, 20.0, t0 - 600, t0 + 600)
    with (
        patch("training.adsb.shutil.which", return_value="/usr/bin/curl"),
        patch(
            "training.adsb.release_asset_urls",
            return_value=("v2026.12.12-planes-readsb-prod-0", ["https://example.invalid/a.tar"]),
        ),
        patch("training.adsb.subprocess.Popen", return_value=_FakeProc(tar_bytes)),
    ):
        fetch_adsb_for_boxes([box], out_path=adsb_out)

    # Verify TrainingAdsbIndex reads it directly
    idx = TrainingAdsbIndex([adsb_out])
    assert idx.active_callsigns(t_center=t0 + 10.0, lat=37.0816, lon=-121.5970) == ("N172EL",)

    # Verify run_crispasr_draft_transcription + --default-utc-start repairs garbled tail using the cache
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
        "c1,wavs/c1.wav,261212_1042.wav,UNKNOWN,UNKNOWN,UNKNOWN,UNKNOWN,5000,9000,4.0\n",
        encoding="utf-8",
    )

    class _FakeClient:
        def __init__(self, *args, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return None

        def transcribe_wav(self, wav_path, *, hotwords=(), hotwords_boost=None):
            # Misheard NATO word ("lina" vs "lima") repaired via ADS-B N172EL!
            return ("san martin traffic skyhawk 1 7 2 echo lina turning base", 0.04, 4.0, False)

    out_csv = tmp_path / "drafts.csv"
    run_crispasr_draft_transcription(
        manifest,
        model=model_file,
        out=out_csv,
        config_dir=cfg,
        default_airport="KE16",
        default_utc_start="2026-12-12T18:42:00Z",
        adsb_files=[adsb_out],
        post_format="training",
        client_factory=_FakeClient,
    )
    with open(out_csv, newline="", encoding="utf-8") as f:
        rows = list(csv.DictReader(f))
    assert len(rows) == 1
    assert "1 7 2 Echo Lima" in rows[0]["normalized_transcription"]


def test_cli_fetch_adsb_and_transcribe_default_utc_start(tmp_path):
    parser = build_parser()
    manifest = tmp_path / "segments_manifest.csv"
    manifest.write_text("clip_id,wav_path\n", encoding="utf-8")

    args_fetch = parser.parse_args(["fetch-adsb", "--manifest", str(manifest), "--default-airport", "KE16"])
    with patch("training.adsb.run_fetch_adsb", return_value=tmp_path / "adsb.json") as mock_fetch:
        args_fetch.func(args_fetch)
    assert mock_fetch.called

    args_tr = parser.parse_args(
        ["transcribe", "--manifest", str(manifest), "--default-utc-start", "2026-12-12T18:42:00Z"]
    )
    with patch("training.draft_pipeline.run_crispasr_draft_transcription", return_value=manifest) as mock_tr:
        args_tr.func(args_tr)
    assert mock_tr.call_args.kwargs["default_utc_start"] == "2026-12-12T18:42:00Z"
