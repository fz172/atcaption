"""P2.2 — latency collection + §6.4 reporting (§11.2).

Covers the pure statistics module, the runtime's per-utterance rows, and the
harness's ``--latency-out`` JSONL + summary integration.
"""

from __future__ import annotations

import json
import threading
from pathlib import Path

import pytest

from atcaption_daemon.latency import (
    TARGET_FINAL_AFTER_END_SEC,
    LatencyCollector,
    LatencyRow,
    format_summary_section,
    percentile,
)
from atcaption_daemon.harness import HarnessResult, format_summary, run_harness
from atcaption_daemon.hotwords.stack import HotwordStackManager
from atcaption_daemon.ipc.contract import TranscriptFinal
from test_harness import fake_stack, make_cfg, speech_wav
from test_runtime import (
    ONE_UTTERANCE,
    FakeTranscriber,
    ScriptedSource,
    make_runtime,
    of_type,
    run_utterance,
)


def _row(i: int = 0, **kw) -> LatencyRow:
    base = dict(
        id=f"id{i}",
        utc_start="2026-12-12T00:00:00Z",
        audio_sec=5.0,
        gate_ms=400.0,
        queue_ms=1.0,
        inference_ms=100.0,
        e2e_ms=110.0,
        open_to_final_ms=510.0,
        decode_x_rt=50.0,
    )
    base.update(kw)
    return LatencyRow(**base)


# ---------------------------------------------------------------------------
# unit: percentile + collector
# ---------------------------------------------------------------------------


def test_percentile_nearest_rank_and_edges():
    vals = [10.0, 20.0, 30.0, 40.0]
    assert percentile(vals, 50) == 20.0  # ceil(0.5*4)=2 → 2nd
    assert percentile(vals, 90) == 40.0  # ceil(0.9*4)=4 → 4th
    assert percentile(vals, 0) == 10.0
    assert percentile(vals, 100) == 40.0
    assert percentile([], 50) is None
    assert percentile([None, 5.0, None], 50) == 5.0  # None filtered


def test_collector_records_dumps_and_counts():
    col = LatencyCollector()
    assert len(col) == 0
    col.record(_row(0))
    col.record(_row(1, e2e_ms=200.0))
    assert len(col) == 2

    out = Path("/tmp") / "atc-latency-test.jsonl"
    n = col.dump_jsonl(out)
    assert n == 2
    lines = [json.loads(x) for x in out.read_text().splitlines()]
    assert [r["id"] for r in lines] == ["id0", "id1"]
    assert lines[1]["e2e_ms"] == 200.0
    out.unlink()


def test_collector_thread_safe():
    col = LatencyCollector()
    errors: list[BaseException] = []

    def hammer(n: int) -> None:
        try:
            for i in range(n):
                col.record(_row(i))
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=hammer, args=(200,)) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errors
    assert len(col) == 800


def test_summary_stats_and_residency_fields():
    col = LatencyCollector()
    # first utterance pays the step-graph-cache build (§6.1 residency effect)
    col.record(_row(0, e2e_ms=900.0, inference_ms=800.0, decode_x_rt=6.25))
    for i in range(1, 9):
        col.record(_row(i, e2e_ms=100.0 + i, inference_ms=100.0, decode_x_rt=50.0))
    s = col.summary()
    assert s["n"] == 9
    assert s["first_e2e_ms"] == 900.0
    assert s["median_e2e_ms"] == 105.0  # sorted: 101..109 → median 105
    assert s["e2e_ms"]["min"] == 101.0
    assert s["e2e_ms"]["max"] == 900.0
    assert s["inference_ms"]["p50"] == 100.0
    assert s["decode_x_rt_p50"] == 50.0
    assert s["audio_sec_total"] == pytest.approx(45.0)
    # residency legs are inference-based (pace-independent) now
    assert s["first_inference_ms"] == 800.0
    assert s["median_inference_ms"] == 100.0


def test_summary_empty():
    assert LatencyCollector().summary() == {"n": 0}


# ---------------------------------------------------------------------------
# unit: human-readable §6.4 summary block
# ---------------------------------------------------------------------------


def test_format_summary_section_empty():
    lines = format_summary_section({"n": 0})
    assert lines == ["  latency    : (no utterances recorded)"]


def test_format_summary_section_reports_and_compares_targets():
    col = LatencyCollector()
    for i in range(5):
        col.record(_row(i, e2e_ms=200.0, inference_ms=150.0, decode_x_rt=33.0))
    s = col.summary()
    text = "\n".join(format_summary_section(s, pacing=1.0))

    assert "5 utterance(s) @ 1x" in text
    assert "p50 200" in text  # e2e line
    assert "×33 realtime" in text  # decode rate
    # §6.4 verdict: p90 (200 ms) ≤ 4000 ms → within target
    assert f"target ≤ {TARGET_FINAL_AFTER_END_SEC:.0f} s" in text
    assert "within target" in text
    # honest N/A for the missing streaming-partial leg (§11.2)
    assert "N/A" in text and "no streaming partials" in text
    # residency leg is inference-based (first 150 vs median 150 here)
    assert "first-utterance inference 150 ms vs median 150 ms" in text


def test_format_summary_section_flags_above_target():
    col = LatencyCollector()
    col.record(_row(0, e2e_ms=5000.0, inference_ms=4900.0))
    text = "\n".join(format_summary_section(col.summary(), pacing=1.0))
    assert "ABOVE" in text


def test_format_summary_section_batch_pacing_suppresses_wall_clock_verdict():
    """Fast/>1× pacing: e2e carries queue dwell → no verdict, honest N/A note.

    The pace-independent legs (inference, decode rate, residency) still print.
    """
    col = LatencyCollector()
    # queue-backlog-shaped numbers: e2e huge, inference small
    col.record(_row(0, e2e_ms=8000.0, inference_ms=150.0, decode_x_rt=33.0, queue_ms=7800.0))
    s = col.summary()
    for pacing in (None, 2.5):
        text = "\n".join(format_summary_section(s, pacing=pacing))
        label = "fast" if pacing is None else "2.5x"
        assert f"{label}" in text
        assert "N/A at" in text and "--pacing 1.0" in text  # explicit suppression note
        assert "within target" not in text and "ABOVE" not in text  # no verdict
        assert "e2e (submit→final" not in text  # wall-clock leg omitted
        assert "inference (/inference wall)" in text  # pace-independent legs kept
        assert "×33 realtime" in text
        assert "first-utterance inference" in text  # residency kept (inference-based)


def test_format_summary_section_slow_pacing_keeps_verdict():
    """≤1× pacing keeps the wall-clock legs + verdict (worker keeps up)."""
    col = LatencyCollector()
    col.record(_row(0, e2e_ms=200.0, inference_ms=150.0, decode_x_rt=33.0))
    text = "\n".join(format_summary_section(col.summary(), pacing=0.5))
    assert "0.5x" in text
    assert "within target" in text


# ---------------------------------------------------------------------------
# runtime integration: rows ride the real pipeline
# ---------------------------------------------------------------------------


def test_runtime_records_latency_rows(tmp_path):
    col = LatencyCollector()
    source = ScriptedSource(ONE_UTTERANCE)
    tr = FakeTranscriber(text="Cessna 123AB, maintain two seven zero.")
    rt, _store, events = make_runtime(
        tmp_path, source, tr, HotwordStackManager(), latency=col
    )
    run_utterance(rt, source, tr, events)

    rows = col.rows
    assert len(rows) == 1
    row = rows[0]
    finals = of_type(events, TranscriptFinal)
    assert row.id == finals[0].id  # row correlates with the emitted final

    # Legs: FakeTranscriber reports latency_sec=0.01 → 10 ms inference.
    # (Canned value — the real e2e wall time can be shorter, so no cross-leg
    # e2e>=inference assertion here; the real-backend corpus run covers that.)
    assert row.inference_ms == pytest.approx(10.0)
    assert row.e2e_ms >= 0
    # Gate-open tracking: the scripted source has a quiet lead, so the gate
    # opened on a tone frame and closed after hangover — wall_open must have
    # been stamped (gate_ms ≈ hangover + detection, > 0).
    assert row.gate_ms is not None and row.gate_ms > 0
    assert row.open_to_final_ms is not None
    assert row.open_to_final_ms >= row.gate_ms
    assert row.queue_ms is not None and row.queue_ms >= 0
    # decode rate: audio_sec per inference second (fake = 50 frames ≈ 5 s)
    assert row.decode_x_rt is not None and row.decode_x_rt > 0


def test_runtime_without_collector_is_unchanged(tmp_path):
    """No collector attached → zero behavioral change (opt-in design)."""
    source = ScriptedSource(ONE_UTTERANCE)
    tr = FakeTranscriber()
    rt, _store, events = make_runtime(tmp_path, source, tr, HotwordStackManager())
    run_utterance(rt, source, tr, events)
    assert len(of_type(events, TranscriptFinal)) == 1


# ---------------------------------------------------------------------------
# harness integration: --latency-out end to end
# ---------------------------------------------------------------------------


def test_harness_latency_report(tmp_path):
    wav = speech_wav(tmp_path / "clip.wav")
    lat_out = tmp_path / "latency.jsonl"
    cfg = make_cfg(tmp_path, [wav], pacing=None, latency_out=lat_out)
    res = run_harness(cfg, stack=fake_stack())

    assert res.latency_summary.get("n", 0) >= 1
    assert lat_out.exists()
    rows = [json.loads(x) for x in lat_out.read_text().splitlines()]
    assert len(rows) == res.latency_summary["n"]
    assert all(r["id"] for r in rows)

    summary_text = format_summary(res, cfg)
    assert "latency →" in summary_text  # outputs line
    assert "§6.4" in summary_text  # target comparison block


def test_harness_summary_includes_latency_section_only_when_requested(tmp_path):
    wav = speech_wav(tmp_path / "clip.wav")
    cfg = make_cfg(tmp_path, [wav], pacing=None)
    res = HarnessResult(clips=1, audio_sec=1.6, pacing=None, latency_summary={})
    assert "§6.4" not in format_summary(res, cfg)
    res.latency_summary = LatencyCollector().summary()  # {"n": 0}
    # n=0 → the section still renders the honest "no utterances" line
    assert "(no utterances recorded)" in format_summary(res, cfg)


def test_cli_accepts_latency_out(tmp_path):
    from atcaption_daemon.harness import build_parser

    args = build_parser().parse_args(["clip.wav", "--latency-out", str(tmp_path / "lat.jsonl")])
    assert args.latency_out == tmp_path / "lat.jsonl"


def test_latency_edge_cases_and_summary_dedup(tmp_path):
    # pacing=0.0 is unpaced/fast → must suppress wall-clock verdict
    col = LatencyCollector()
    col.record(_row(0, e2e_ms=8000.0, inference_ms=100.0, decode_x_rt=50.0))
    text_zero = "\n".join(format_summary_section(col.summary(), pacing=0.0))
    assert "fast" in text_zero and "within target" not in text_zero and "ABOVE" not in text_zero

    # p90=None in e2e_ms must not raise TypeError
    summary_none = col.summary()
    summary_none["e2e_ms"] = {"min": None, "p50": None, "p90": None, "max": None}
    text_none = "\n".join(format_summary_section(summary_none, pacing=1.0))
    assert "no finite e2e samples" in text_none

    # dump_jsonl creates missing parent directories
    nested = tmp_path / "sub" / "dir" / "lat.jsonl"
    assert col.dump_jsonl(nested) == 1
    assert nested.is_file()

    # format_summary omits redundant submit->final line at fast pacing & when latency_summary is present
    wav = speech_wav(tmp_path / "clip.wav")
    cfg = make_cfg(tmp_path, [wav], pacing=None)
    res = HarnessResult(
        clips=1,
        audio_sec=1.6,
        pacing=None,
        latency_ms=[1234],
        latency_summary=col.summary(),
    )
    rendered = format_summary(res, cfg)
    assert "(submit→final)" not in rendered
    res_no_sum = HarnessResult(clips=1, audio_sec=1.6, pacing=None, latency_ms=[1234])
    assert "(submit→final)" not in format_summary(res_no_sum, cfg)