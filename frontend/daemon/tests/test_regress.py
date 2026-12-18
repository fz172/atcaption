"""P2.3 tests: the deterministic regression suite (``atcaption-harness regress``).

Done-when (REQUIREMENTS §15): *exits non-zero on unexpected transcript
changes; passes on a clean tree.* Coverage:

* unit: manifest load/validate, final↔golden matching (exact / changed /
  extra / missing / reordered), the frozen shared WER scorer, report
  formatting, ``--update`` manifest rewriting (+ refusal on broken runs),
  CLI exit codes,
* e2e with a fake STT stack: pass / changed / WER-over-bound / update,
* e2e with the REAL stack over the committed assets (skipped when the
  model/binary are absent, e.g. CI): clean tree → exit 0; injected golden
  change → exit 1.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from atcaption_daemon import regress
from atcaption_daemon.harness import main as harness_main
from atcaption_daemon.launch import SttStack
from atcaption_daemon.regress import (
    RegressConfig,
    RegressError,
    RegressReport,
    format_regress_report,
    load_manifest,
    match_finals,
    regress_main,
    run_regress,
    update_manifest,
)
from atcaption_daemon.stt.server_backend import InferenceError, TranscriptionResult

# pytest prepend import mode: sibling test modules are importable.
from test_harness import _FakeSupervisor, speech_wav

from test_runtime import FakeTranscriber

REPO_ROOT = Path(__file__).resolve().parents[3]
MODEL = REPO_ROOT / "releases" / "model" / "model-q8_0.gguf"
CRISPARS_BIN = REPO_ROOT / "models" / "crispasr" / "crispasr"
COMMITTED_MANIFEST = Path(__file__).resolve().parent / "assets" / "atc" / "manifest.json"

requires_real_stack = pytest.mark.skipif(
    not (MODEL.is_file() and CRISPARS_BIN.is_file()),
    reason="crispasr binary or model not present (CI)",
)


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


class ScriptedTranscriber(FakeTranscriber):
    """FakeTranscriber that returns a *different* text per call (FIFO)."""

    def __init__(self, texts: list[str], **kw):
        super().__init__(texts[0], **kw)
        self._texts = list(texts)
        self._i = 0

    def transcribe(self, pcm, *, hotwords=None, hotwords_boost=None):
        i = min(self._i, len(self._texts) - 1)
        self._i += 1
        # keep the parent's call recording / blocking / failure machinery
        self.calls.append((len(pcm), tuple(hotwords or ()), hotwords_boost))
        self.entered.set()
        if self._fail_times > 0:
            self._fail_times -= 1
            raise InferenceError(500, "fake failure")
        return TranscriptionResult(
            text=self._texts[i],
            segments=(),
            audio_duration_sec=len(pcm) / 32000.0,
            latency_sec=0.01,
        )


def scripted_stack(texts: list[str], **kw) -> SttStack:
    return SttStack(
        supervisor=_FakeSupervisor(),
        transcriber=ScriptedTranscriber(texts, **kw),
        on_server_down=lambda: True,
        version="test+scripted",
    )


def make_regress_env(tmp_path: Path, assets: list[dict]) -> tuple[Path, list[Path]]:
    """Write a temp manifest + gate-openable wavs; returns (manifest, wavs).

    ``assets`` entries: ``{"file", "transcription", "expected_text"}``.
    """
    for i, a in enumerate(assets):
        p = tmp_path / a["file"]
        speech_wav(p, tone_sec=0.5 + 0.1 * i)  # distinct lengths → distinct pcm sizes
    manifest = tmp_path / "manifest.json"
    manifest.write_text(
        json.dumps({"assets": assets}, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    return manifest, [tmp_path / a["file"] for a in assets]


# ---------------------------------------------------------------------------
# unit: manifest loading
# ---------------------------------------------------------------------------


def test_load_manifest_committed():
    base, assets = load_manifest(COMMITTED_MANIFEST)
    assert len(assets) == 10
    assert base == COMMITTED_MANIFEST.parent
    for a in assets:
        assert Path(a["_path"]).is_file()
        assert a["transcription"].strip() and a["expected_text"].strip()


def test_load_manifest_missing_file(tmp_path: Path):
    with pytest.raises(RegressError, match="not found"):
        load_manifest(tmp_path / "nope.json")


def test_load_manifest_bad_json(tmp_path: Path):
    p = tmp_path / "m.json"
    p.write_text("{not json", encoding="utf-8")
    with pytest.raises(RegressError, match="cannot read"):
        load_manifest(p)


def test_load_manifest_requires_assets(tmp_path: Path):
    p = tmp_path / "m.json"
    p.write_text(json.dumps({"description": "x"}), encoding="utf-8")
    with pytest.raises(RegressError, match="non-empty list"):
        load_manifest(p)


def test_load_manifest_requires_keys_and_files(tmp_path: Path):
    p = tmp_path / "m.json"
    p.write_text(json.dumps({"assets": [{"file": "a.wav", "transcription": "t"}]}), encoding="utf-8")
    with pytest.raises(RegressError, match="expected_text"):
        load_manifest(p)
    # key present but the audio file does not exist
    p.write_text(
        json.dumps({"assets": [{"file": "a.wav", "transcription": "t", "expected_text": "e"}]}),
        encoding="utf-8",
    )
    with pytest.raises(RegressError, match="not found"):
        load_manifest(p)


# ---------------------------------------------------------------------------
# unit: matching
# ---------------------------------------------------------------------------

_ASSETS = [
    {"file": "a.wav", "transcription": "alpha", "expected_text": "alpha bravo"},
    {"file": "b.wav", "transcription": "bravo", "expected_text": "charlie delta"},
    {"file": "c.wav", "transcription": "delta", "expected_text": "echo foxtrot"},
]


def test_match_finals_exact():
    results, unexpected = match_finals(["alpha bravo", "charlie delta", "echo foxtrot"], _ASSETS)
    assert [r.status for r in results] == ["match"] * 3
    assert unexpected == []


def test_match_finals_is_order_free():
    results, unexpected = match_finals(["echo foxtrot", "alpha bravo", "charlie delta"], _ASSETS)
    assert all(r.status == "match" for r in results)
    assert unexpected == []


def test_match_finals_changed_text():
    # c's golden differs → c missing + one unexpected final
    results, unexpected = match_finals(
        ["alpha bravo", "charlie delta", "echo foxtrot golf"], _ASSETS
    )
    by_file = {r.file: r for r in results}
    assert by_file["c.wav"].status == "missing"
    assert by_file["a.wav"].status == by_file["b.wav"].status == "match"
    assert unexpected == ["echo foxtrot golf"]


def test_match_finals_missing_utterance():
    results, unexpected = match_finals(["alpha bravo"], _ASSETS)
    assert [r.status for r in results] == ["match", "missing", "missing"]
    assert unexpected == []


def test_match_finals_extra_final():
    results, unexpected = match_finals(
        ["alpha bravo", "charlie delta", "echo foxtrot", "golf hotel"], _ASSETS
    )
    assert all(r.status == "match" for r in results)
    assert unexpected == ["golf hotel"]


# ---------------------------------------------------------------------------
# unit: frozen WER scorer (shared module — training/benchmarks methodology)
# ---------------------------------------------------------------------------


def test_wer_scorer_via_shared():
    from atcaption_daemon import shared

    # ATC harmonization: spoken numbers == digits (format noise, not errors)
    assert shared.score_wer("climb two zero thousand", "climb 20000") == 0.0
    assert shared.score_wer("runway two seven left", "runway 27 left") == 0.0
    # one substitution out of three words
    assert shared.score_wer("alpha bravo charlie", "alpha bravo delta") == pytest.approx(1 / 3)
    # empty reference conventions
    assert shared.score_wer("", "") == 0.0
    assert shared.score_wer("", "extra") == 1.0
    # corpus-level aggregation matches the training-side methodology
    mod = shared.wer_module()
    ref = mod.eval_normalize_words("climb two zero thousand")
    hyp = mod.eval_normalize_words("climb 20000")
    assert mod.levenshtein(ref, hyp) == 0


def test_score_asset_wer_counts():
    wer, err, nref = regress._score_asset_wer("runway two seven left", "runway 27 right")
    assert (err, nref) == (1, 3)
    assert wer == pytest.approx(1 / 3)


# ---------------------------------------------------------------------------
# unit: report formatting
# ---------------------------------------------------------------------------


def _report(**kw) -> RegressReport:
    results, unexpected = match_finals(
        kw.pop("finals", ["alpha bravo", "charlie delta", "echo foxtrot"]), _ASSETS
    )
    r = regress.RegressReport(manifest_path=Path("/tmp/m.json"), results=results, unexpected_finals=unexpected, **kw)
    return r


def test_format_report_pass():
    text = format_regress_report(_report())
    assert "PASS" in text and "3/3 goldens reproduced" in text
    assert "corpus wer" in text


def test_format_report_fail():
    r = _report(finals=["alpha bravo", "charlie delta"])  # c.wav missing
    text = format_regress_report(r)
    assert "FAIL" in text and "1 asset(s) regressed" in text
    assert "no final matched" in text
    assert not r.passed


def test_format_report_rebaselined():
    r = _report()
    r.updated = True
    r.rescored = 2
    text = format_regress_report(r)
    assert "RE-BASELINED" in text and "2 asset(s) changed" in text


# ---------------------------------------------------------------------------
# unit: --update manifest rewriting
# ---------------------------------------------------------------------------


def test_update_manifest_rewrites_golden_keys_only(tmp_path: Path):
    p = tmp_path / "m.json"
    data = {
        "description": "keep me",
        "assets": [
            {"file": "a.wav", "transcription": "alpha", "expected_text": "old text", "note": "keep me too"},
            {"file": "b.wav", "transcription": "bravo", "expected_text": "other", "wer_vs_truth": 0.5},
        ],
    }
    p.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    assets = [
        {"file": "a.wav", "transcription": "alpha", "expected_text": "old text"},
        {"file": "b.wav", "transcription": "bravo", "expected_text": "other"},
    ]
    update_manifest(p, assets, ["new text", "other"], [0.0, 0.5])
    out = json.loads(p.read_text(encoding="utf-8"))
    assert out["description"] == "keep me"  # untouched keys survive
    assert out["assets"][0]["expected_text"] == "new text"
    assert out["assets"][0]["wer_vs_truth"] == 0.0
    assert out["assets"][0]["note"] == "keep me too"
    assert out["assets"][1]["expected_text"] == "other"  # unchanged → same value
    assert p.read_text(encoding="utf-8").endswith("\n")


# ---------------------------------------------------------------------------
# e2e with the fake stack
# ---------------------------------------------------------------------------

_GOLDENS = ["Alpha Bravo", "Charlie Delta", "Echo Foxtrot"]


def _fake_cfg(tmp_path: Path, manifest: Path) -> RegressConfig:
    return RegressConfig(manifest_path=manifest, config_path=tmp_path / "settings.json")


def test_run_regress_fake_pass(tmp_path: Path):
    manifest, _ = make_regress_env(
        tmp_path,
        [
            {"file": "a.wav", "transcription": "alpha bravo", "expected_text": "alpha bravo"},
            {"file": "b.wav", "transcription": "charlie delta", "expected_text": "charlie delta"},
        ],
    )
    report = run_regress(_fake_cfg(tmp_path, manifest), stack=scripted_stack(_GOLDENS[:2]))
    assert report.passed
    assert report.matched == 2
    assert report.corpus_wer == 0.0
    assert "PASS" in format_regress_report(report)


def test_run_regress_fake_changed(tmp_path: Path):
    manifest, _ = make_regress_env(
        tmp_path,
        [
            {"file": "a.wav", "transcription": "alpha bravo", "expected_text": "alpha bravo"},
            {"file": "b.wav", "transcription": "charlie delta", "expected_text": "charlie delta"},
        ],
    )
    # b decodes differently than its stored golden
    report = run_regress(_fake_cfg(tmp_path, manifest), stack=scripted_stack(["alpha bravo", "charlie foxtrot"]))
    assert not report.passed
    by_file = {r.file: r for r in report.results}
    assert by_file["b.wav"].status == "missing"
    assert report.unexpected_finals == ["Charlie Foxtrot"]


def test_run_regress_fake_wer_over_bound(tmp_path: Path):
    """Golden reproduced token-exactly, but the decode is far from ground
    truth → WER gate fails even though determinism holds."""
    manifest, _ = make_regress_env(
        tmp_path,
        [
            {
                "file": "a.wav",
                "transcription": "climb two zero thousand feet maintain two seven zero",
                "expected_text": "alpha bravo charlie",  # golden is garbage vs truth
            },
        ],
    )
    report = run_regress(_fake_cfg(tmp_path, manifest), stack=scripted_stack(["alpha bravo charlie"]))
    assert report.results[0].status == "match"  # determinism holds …
    assert report.results[0].wer_over  # … but quality gate trips
    assert not report.passed
    assert "FAIL" in format_regress_report(report)


def test_run_regress_fake_per_asset_max_wer_bound(tmp_path: Path):
    """An asset's own ``max_wer`` overrides the global bound (documented
    per-asset exception): a decode that trips the global 0.07 gate passes
    when the asset carries a looser, explicitly-noted bound."""
    manifest, _ = make_regress_env(
        tmp_path,
        [
            {
                "file": "a.wav",
                "transcription": "alpha bravo charlie delta",
                "expected_text": "alpha bravo charlie",  # 1/4 words off-truth → WER 0.25
                "max_wer": 0.5,
            },
        ],
    )
    report = run_regress(_fake_cfg(tmp_path, manifest), stack=scripted_stack(["alpha bravo charlie"]))
    r = report.results[0]
    assert r.status == "match" and r.wer == 0.25
    assert r.max_wer == 0.5 and not r.wer_over
    assert report.passed
    assert "≤ 0.50" in format_regress_report(report)


def test_run_regress_global_bound_applies_without_asset_field(tmp_path: Path):
    """Same decode, no per-asset field → the global 0.07 gate still trips."""
    manifest, _ = make_regress_env(
        tmp_path,
        [
            {
                "file": "a.wav",
                "transcription": "alpha bravo charlie delta",
                "expected_text": "alpha bravo charlie",  # WER 0.25 > global 0.07
            },
        ],
    )
    report = run_regress(_fake_cfg(tmp_path, manifest), stack=scripted_stack(["alpha bravo charlie"]))
    assert report.results[0].wer == 0.25
    assert report.results[0].max_wer == regress._DEFAULT_MAX_WER
    assert report.results[0].wer_over and not report.passed


def test_asset_max_wer_validation():
    assert regress._asset_max_wer({}, 0.07) == 0.07
    assert regress._asset_max_wer({"max_wer": None}, 0.07) == 0.07
    assert regress._asset_max_wer({"max_wer": 0.5}, 0.07) == 0.5
    assert regress._asset_max_wer({"max_wer": "0.25"}, 0.07) == 0.25  # numeric string ok
    with pytest.raises(RegressError, match="must be a number"):
        regress._asset_max_wer({"file": "x.wav", "max_wer": "loose"}, 0.07)
    with pytest.raises(RegressError, match=r"\[0, 1\]"):
        regress._asset_max_wer({"file": "x.wav", "max_wer": 1.5}, 0.07)


def test_run_regress_update_rewrite(tmp_path: Path):
    manifest, _ = make_regress_env(
        tmp_path,
        [
            {"file": "a.wav", "transcription": "alpha bravo", "expected_text": "stale golden", "wer_vs_truth": 0.5},
            {"file": "b.wav", "transcription": "charlie delta", "expected_text": "Charlie Delta", "wer_vs_truth": 0.0},
        ],
    )
    report = run_regress(
        RegressConfig(manifest_path=manifest, config_path=tmp_path / "s.json", update=True),
        stack=scripted_stack(["alpha bravo", "charlie delta"]),
    )
    # only a.wav actually changed (stale golden + stale wer); b.wav reproduces
    assert report.updated and report.rescored == 1
    out = json.loads(manifest.read_text(encoding="utf-8"))
    assert out["assets"][0]["expected_text"] == "Alpha Bravo"  # re-baselined
    assert out["assets"][0]["wer_vs_truth"] == 0.0
    assert out["assets"][1]["expected_text"] == "Charlie Delta"  # unchanged


def test_run_regress_update_refused_on_wer_over(tmp_path: Path):
    """--update must not enshrine a decode worse than the WER bound."""
    manifest, _ = make_regress_env(
        tmp_path,
        [
            {"file": "a.wav", "transcription": "alpha bravo", "expected_text": "alpha bravo"},
        ],
    )
    report = run_regress(
        RegressConfig(manifest_path=manifest, config_path=tmp_path / "s.json", update=True, max_wer=0.0),
        stack=scripted_stack(["alpha charlie"]),  # 1 word error → WER 0.5 > 0.0
    )
    assert not report.updated
    assert json.loads(manifest.read_text(encoding="utf-8"))["assets"][0]["expected_text"] == "alpha bravo"


def test_run_regress_update_honors_per_asset_max_wer(tmp_path: Path):
    """--update refuses decodes over the bound — but a per-asset bound that
    covers the decode lets the re-baseline through (the v9-promotion pattern:
    global gate stays strict, one documented asset carries the exception)."""
    manifest, _ = make_regress_env(
        tmp_path,
        [
            {"file": "a.wav", "transcription": "alpha bravo", "expected_text": "alpha bravo"},
        ],
    )
    data = json.loads(manifest.read_text(encoding="utf-8"))
    data["assets"][0]["max_wer"] = 0.6  # documented exception covers the 0.5 decode
    manifest.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    report = run_regress(
        RegressConfig(manifest_path=manifest, config_path=tmp_path / "s.json", update=True, max_wer=0.0),
        stack=scripted_stack(["alpha charlie"]),
    )
    assert report.updated
    assert json.loads(manifest.read_text(encoding="utf-8"))["assets"][0]["expected_text"] == "Alpha Charlie"


def test_run_regress_update_refused_on_errors(tmp_path: Path):
    manifest, _ = make_regress_env(
        tmp_path,
        [
            {"file": "a.wav", "transcription": "alpha bravo", "expected_text": "alpha bravo"},
            {"file": "b.wav", "transcription": "charlie delta", "expected_text": "charlie delta"},
        ],
    )
    before = manifest.read_text(encoding="utf-8")
    report = run_regress(
        RegressConfig(manifest_path=manifest, config_path=tmp_path / "s.json", update=True),
        stack=scripted_stack(["alpha bravo", "charlie delta"], fail_times=1),
    )
    assert report.harness_errors >= 1
    assert not report.updated
    assert manifest.read_text(encoding="utf-8") == before  # golden untouched


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def test_regress_cli_bad_manifest_exit_2(tmp_path: Path, capsys):
    rc = regress_main(["--manifest", str(tmp_path / "nope.json"), "--log-level", "error"])
    assert rc == 2
    assert "error" in capsys.readouterr().err


def test_harness_main_dispatches_regress(tmp_path: Path):
    # `atcaption-harness regress …` routes to the subcommand (bad manifest → 2)
    rc = harness_main(["regress", "--manifest", str(tmp_path / "nope.json"), "--log-level", "error"])
    assert rc == 2


# ---------------------------------------------------------------------------
# e2e with the REAL stack (P2.3 done-when)
# ---------------------------------------------------------------------------


@requires_real_stack
def test_regress_real_stack_clean_tree_passes(tmp_path: Path):
    """The done-when, on a clean tree: exit 0, every golden reproduced.
    Also covers ``--json-out`` (machine-readable report for CI)."""
    out = tmp_path / "report.json"
    rc = regress_main(["--log-level", "error", "--json-out", str(out)])
    assert rc == 0
    data = json.loads(out.read_text(encoding="utf-8"))
    assert data["passed"] is True
    assert data["assets"] == 10
    assert data["matched"] == 10
    assert data["unexpected_finals"] == 0


@requires_real_stack
def test_regress_real_stack_red_on_injected_change(tmp_path: Path):
    """The done-when, red path: a perturbed golden → exit 1 (the real
    decode no longer matches the stored text)."""
    data = json.loads(COMMITTED_MANIFEST.read_text(encoding="utf-8"))
    # absolute paths (the temp manifest lives elsewhere) + one perturbed golden
    for a in data["assets"]:
        a["file"] = str(COMMITTED_MANIFEST.parent / a["file"])
    data["assets"][4]["expected_text"] += " zulu"
    p = tmp_path / "manifest.json"
    p.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")

    rc = regress_main(["--manifest", str(p), "--log-level", "error"])
    assert rc == 1


def test_regress_isolates_from_ambient_settings(tmp_path: Path, monkeypatch):
    ambient = tmp_path / "ambient_settings.json"
    from atcaption_daemon.settings import Settings, SettingsStore

    # Squelch=0.99 would silence the synthetic tone if leaked into regress.
    SettingsStore(ambient).save(Settings(squelch=0.99))
    monkeypatch.setattr("atcaption_daemon.harness.default_settings_path", lambda: ambient)
    manifest, _ = make_regress_env(
        tmp_path,
        [{"file": "a.wav", "transcription": "alpha bravo", "expected_text": "alpha bravo"}],
    )
    report = run_regress(RegressConfig(manifest_path=manifest), stack=scripted_stack(["alpha bravo"]))
    assert report.passed


def test_regress_single_fixture_manifest_load_and_update(tmp_path: Path):
    speech_wav(tmp_path / "clip.wav", tone_sec=0.5)
    m = tmp_path / "fixture.json"
    m.write_text(
        json.dumps(
            {"file": "clip.wav", "transcription": "alpha bravo", "expected_text": "stale"},
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    _, assets = load_manifest(m)
    assert len(assets) == 1
    report = run_regress(
        RegressConfig(manifest_path=m, update=True),
        stack=scripted_stack(["alpha bravo"]),
    )
    assert report.updated and report.passed
    assert report.unexpected_finals == []
    assert report.corpus_wer == 0.0
    updated_doc = json.loads(m.read_text(encoding="utf-8"))
    assert updated_doc["expected_text"] == "Alpha Bravo"
    assert updated_doc["wer_vs_truth"] == 0.0


def test_regress_report_formatting_and_json_details():
    r_wer = _report()
    r_wer.results[0].wer = 0.08
    r_wer.results[0].wer_over = True
    text_wer = format_regress_report(r_wer)
    assert "FAIL!" in text_wer and "(> 0.07)" in text_wer

    r_extra = _report(finals=["alpha bravo", "charlie delta", "echo foxtrot", "extra phrase"])
    text_extra = format_regress_report(r_extra)
    assert "0 asset(s) regressed" not in text_extra
    assert "1 unexpected final(s)" in text_extra
    js = r_extra.to_json()
    assert js["unexpected_finals"] == 1
    assert js["unexpected_final_texts"] == ["extra phrase"]


def test_update_manifest_preserves_duplicate_filenames_by_index(tmp_path: Path):
    p = tmp_path / "dup.json"
    data = {
        "assets": [
            {"file": "a.wav", "transcription": "alpha", "expected_text": "old 1"},
            {"file": "a.wav", "transcription": "bravo", "expected_text": "old 2"},
        ]
    }
    p.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    update_manifest(p, data["assets"], ["new 1", "new 2"], [0.0, 0.1])
    out = json.loads(p.read_text(encoding="utf-8"))
    assert [a["expected_text"] for a in out["assets"]] == ["new 1", "new 2"]