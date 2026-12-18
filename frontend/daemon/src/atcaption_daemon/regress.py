"""``atcaption-harness regress`` — the deterministic regression suite (P2.3, §11.2).

Done-when (REQUIREMENTS §15): *exits non-zero on unexpected transcript
changes; passes on a clean tree.*

How it works:

1. Load a **manifest** (default: ``tests/assets/atc/manifest.json``) — one
   entry per audio asset with the ground-truth ``transcription`` and the
   stored pipeline golden ``expected_text`` (the exact §6.5-normalized wire
   text the real stack produced; see the manifest's ``fields`` block).
2. Replay every asset through the *real* runtime at batch pace (the harness
   run itself — same gate, hotwords, backend, guards as production).
3. **Determinism check:** every ``transcript.final`` must match exactly one
   stored ``expected_text`` (alphanumeric token comparison — frames carry no
   filename, golden texts are unique), and every asset must be matched. Any
   unexpected final, missing asset, error frame, or drop fails the run.
4. **WER quality gate:** each final is scored against the ground truth with
   the frozen shared scorer (:mod:`atcaption.wer` — the same methodology the
   training-side benchmark evaluator uses, reached via
   ``atcaption_daemon.shared`` per §12.4/B10). Per-clip WER must stay within
   its bound — the asset's own manifest ``max_wer`` field if present (a
   documented per-asset exception, e.g. a known model regression), else the
   global ``--max-wer`` (default 0.07). This also guards hand-edited goldens:
   text too far from ground truth is refused.
5. ``--update`` re-baselines: after a *structurally clean* run (no errors,
   no drops, one final per asset — replay order is FIFO, so final *i* is
   asset *i*), the manifest's ``expected_text``/``wer_vs_truth`` are rewritten
   from the current run. Refused if any new decode exceeds its bound (the
   per-asset ``max_wer`` if present, else ``--max-wer``).

Headless by construction (no UI, no socket): CI-runnable — ``atcaption-harness
regress --strict`` semantics are built in (exit 1 on regression, 2 on bad
input/config). The real-stack run skips nothing: CI without the model/binary
gets the manifest/matching unit coverage; the full e2e regression runs wherever
the stack is present.

Pure stdlib on the daemon side — §12.4.
"""

from __future__ import annotations

import argparse
import json
import logging
import re
import sys
import tempfile
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from atcaption_daemon import shared
from atcaption_daemon.harness import (
    HarnessConfig,
    HarnessError,
    HarnessResult,
    parse_pacing,
    run_harness,
)
from atcaption_daemon.launch import SttStack

__all__ = [
    "RegressAssetResult",
    "RegressConfig",
    "RegressError",
    "RegressReport",
    "build_regress_parser",
    "format_regress_report",
    "load_manifest",
    "match_finals",
    "regress_main",
    "run_regress",
    "update_manifest",
]

_LOG = logging.getLogger("atcaption_daemon.regress")

#: Default manifest: the 10 committed test assets (``tests/assets/atc``).
_DEFAULT_MANIFEST = Path(__file__).resolve().parents[2] / "tests" / "assets" / "atc" / "manifest.json"

#: Default per-clip WER bound vs ground truth — the manifest's validated
#: bound ("harness-path baselines WER ≤ 0.07 vs ground truth").
_DEFAULT_MAX_WER = 0.07

_TOK = lambda s: re.findall(r"[a-z0-9]+", s.lower())  # noqa: E731


class RegressError(Exception):
    """Bad manifest/arguments — reported as a clean CLI error, not a traceback."""


# ---------------------------------------------------------------------------
# results
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class RegressAssetResult:
    """One manifest asset's regression verdict."""

    file: str
    #: ``match`` (golden reproduced token-exactly) or ``missing`` (no final
    #: matched this asset's golden — its text changed or the utterance vanished).
    status: str
    expected_text: str
    got_text: str | None = None
    #: Recomputed WER of ``got_text`` vs ground truth (None when unmatched).
    wer: float | None = None
    #: Stored ``wer_vs_truth`` from the manifest (may be stale pre-rescore).
    stored_wer: float | None = None
    #: True when the recomputed WER exceeds the bound.
    wer_over: bool = False
    #: Effective WER bound for this asset: the manifest's per-asset
    #: ``max_wer`` field when present, else the run's global bound.
    max_wer: float = _DEFAULT_MAX_WER


@dataclass(slots=True)
class RegressReport:
    manifest_path: Path
    results: list[RegressAssetResult] = field(default_factory=list)
    unexpected_finals: list[str] = field(default_factory=list)
    harness_errors: int = 0
    harness_drops: int = 0
    error_msgs: list[str] = field(default_factory=list)
    max_wer: float = _DEFAULT_MAX_WER
    #: Corpus WER (Σ word errors / Σ reference words — training-side methodology).
    corpus_wer: float = 0.0
    corpus_word_errors: int = 0
    corpus_ref_words: int = 0
    #: ``--update``: manifest rewritten from this run.
    updated: bool = False
    #: ``--update``: assets whose expected_text/wer_vs_truth changed.
    rescored: int = 0

    @property
    def matched(self) -> int:
        return sum(1 for r in self.results if r.status == "match")

    @property
    def passed(self) -> bool:
        """Clean-tree verdict: every asset reproduced its golden, every final
        consumed, no error frames/drops, every WER within the bound."""
        if self.harness_errors or self.harness_drops or self.unexpected_finals:
            return False
        return all(r.status == "match" and not r.wer_over for r in self.results)

    def to_json(self) -> dict[str, Any]:
        return {
            "manifest": str(self.manifest_path),
            "passed": self.passed,
            "updated": self.updated,
            "rescored": self.rescored,
            "assets": len(self.results),
            "matched": self.matched,
            "unexpected_finals": len(self.unexpected_finals),
            "unexpected_final_texts": list(self.unexpected_finals),
            "harness_errors": self.harness_errors,
            "harness_drops": self.harness_drops,
            "max_wer": self.max_wer,
            "corpus_wer": self.corpus_wer,
            "corpus_word_errors": self.corpus_word_errors,
            "corpus_ref_words": self.corpus_ref_words,
            "results": [
                {
                    "file": r.file,
                    "status": r.status,
                    "wer": r.wer,
                    "stored_wer": r.stored_wer,
                    "wer_over": r.wer_over,
                    "max_wer": r.max_wer,
                    "expected_text": r.expected_text,
                    "got_text": r.got_text,
                }
                for r in self.results
            ],
            "error_msgs": self.error_msgs,
        }


# ---------------------------------------------------------------------------
# manifest + matching (pure — unit-testable without the STT stack)
# ---------------------------------------------------------------------------


def load_manifest(path: Path) -> tuple[Path, list[dict[str, Any]]]:
    """Load + validate a regression manifest. Returns ``(manifest_dir, assets)``.

    Each asset must carry ``file``, ``transcription`` (ground truth) and
    ``expected_text`` (stored golden); ``file`` resolves against the
    manifest's directory (absolute paths kept as-is) and must exist.
    """
    path = Path(path)
    if not path.is_file():
        raise RegressError(f"manifest not found: {path}")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise RegressError(f"cannot read manifest {path}: {exc}") from exc
    if (
        isinstance(data, dict)
        and "assets" not in data
        and all(k in data for k in ("file", "transcription", "expected_text"))
    ):
        assets: Any = [data]
    else:
        assets = data.get("assets") if isinstance(data, dict) else None
    if not isinstance(assets, list) or not assets:
        raise RegressError(f"manifest {path}: 'assets' must be a non-empty list")
    base = path.parent
    out: list[dict[str, Any]] = []
    for i, a in enumerate(assets):
        if not isinstance(a, dict):
            raise RegressError(f"manifest {path}: asset #{i} is not an object")
        for key in ("file", "transcription", "expected_text"):
            val = a.get(key)
            if not isinstance(val, str) or not val.strip():
                raise RegressError(f"manifest {path}: asset #{i} missing '{key}'")
        p = Path(a["file"])
        p = p if p.is_absolute() else base / p
        if not p.is_file():
            raise RegressError(f"manifest {path}: asset file not found: {p}")
        out.append({**a, "_path": str(p)})
    return base, out


def match_finals(
    finals: list[str], assets: list[dict[str, Any]]
) -> tuple[list[RegressAssetResult], list[str]]:
    """Diff final texts against stored goldens. Returns ``(results, unexpected)``.

    Token-exact matching (frames carry no filename; golden texts are unique):
    each final consumes the first asset whose ``expected_text`` tokenizes
    identically. Results are aligned to ``assets`` order; a final that matches
    no golden is *unexpected*, an asset no final matched is *missing*.
    """
    by_tokens: dict[tuple[str, ...], deque[int]] = {}
    for i, a in enumerate(assets):
        by_tokens.setdefault(tuple(_TOK(a["expected_text"])), deque()).append(i)
    got_by_asset: dict[int, str] = {}
    unexpected: list[str] = []
    for f in finals:
        q = by_tokens.get(tuple(_TOK(f)))
        if q:
            got_by_asset[q.popleft()] = f
        else:
            unexpected.append(f)
    results: list[RegressAssetResult] = []
    for i, a in enumerate(assets):
        got = got_by_asset.get(i)
        results.append(
            RegressAssetResult(
                file=a["file"],
                status="match" if got is not None else "missing",
                expected_text=a["expected_text"],
                got_text=got,
                stored_wer=a.get("wer_vs_truth"),
            )
        )
    return results, unexpected


def _score_asset_wer(transcription: str, hypothesis: str) -> tuple[float, int, int]:
    """(wer, word_errors, ref_words) via the frozen shared scorer."""
    mod = shared.wer_module()
    expander = getattr(shared.postprocess_module(), "expand_compact_display", None)
    effective_hyp = expander(hypothesis) if expander is not None else hypothesis
    ref = mod.eval_normalize_words(transcription)
    hyp = mod.eval_normalize_words(effective_hyp)
    err = mod.levenshtein(ref, hyp)
    if not ref:
        return (0.0 if not hyp else 1.0), err, 0
    return err / len(ref), err, len(ref)


def _asset_max_wer(asset: dict[str, Any], default: float) -> float:
    """Resolve one asset's WER bound: optional manifest ``max_wer`` field,
    else the run's global bound.

    A per-asset bound is a *documented exception* (e.g. a known model
    regression on one held-out asset, recorded in the asset's ``note``) —
    it loosens that one clip without weakening the global gate.
    """
    v = asset.get("max_wer")
    if v is None:
        return default
    try:
        bound = float(v)
    except (TypeError, ValueError):
        raise RegressError(
            f"asset {asset.get('file')!r}: max_wer must be a number, got {v!r}"
        ) from None
    if not 0.0 <= bound <= 1.0:
        raise RegressError(
            f"asset {asset.get('file')!r}: max_wer must be in [0, 1], got {bound}"
        )
    return bound


# ---------------------------------------------------------------------------
# the run
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class RegressConfig:
    manifest_path: Path = _DEFAULT_MANIFEST
    max_wer: float = _DEFAULT_MAX_WER
    #: Pacing for the replay (None = fast/batch — the regression default;
    #: transcripts are pace-invariant, verified cross-pace).
    pacing: float | None = None
    #: Re-baseline the manifest from this run (structurally clean runs only).
    update: bool = False
    # stack overrides (None → defaults, same as the harness)
    config_path: Path | None = None
    model: Path | None = None
    crispasr_bin: Path | None = None


def run_regress(
    cfg: RegressConfig,
    *,
    stack: SttStack | None = None,
    logger: logging.Logger | None = None,
) -> RegressReport:
    """Replay the manifest's assets through the real pipeline and diff.

    ``stack`` injection exists for tests (fake STT); production leaves it None
    and gets the supervised crispasr server (built + torn down by the harness).
    """
    log = logger or _LOG
    if not 0.0 <= cfg.max_wer <= 1.0:
        raise RegressError(f"--max-wer must be in [0, 1], got {cfg.max_wer}")
    _manifest_dir, assets = load_manifest(cfg.manifest_path)
    inputs = tuple(Path(a["_path"]) for a in assets)

    log.info("regress: %d asset(s) from %s", len(assets), cfg.manifest_path)

    def _run_with_config(config_path: Path) -> HarnessResult:
        hcfg = HarnessConfig(
            inputs=inputs,
            pacing=cfg.pacing,
            config_path=config_path,
            model=cfg.model,
            crispasr_bin=cfg.crispasr_bin,
        )
        return run_harness(hcfg, stack=stack, logger=log)

    if cfg.config_path is None:
        # Isolate from the user's ambient ~/.config/atcaption/settings.json so
        # saved squelch/location/logging/gps never perturb deterministic regression.
        with tempfile.TemporaryDirectory(prefix="atcaption-regress-") as tmp_dir:
            res = _run_with_config(Path(tmp_dir) / "settings.json")
    else:
        res = _run_with_config(cfg.config_path)

    results, unexpected = match_finals(res.final_texts, assets)

    report = RegressReport(
        manifest_path=Path(cfg.manifest_path),
        results=results,
        unexpected_finals=unexpected,
        harness_errors=res.errors,
        harness_drops=res.drops,
        error_msgs=res.error_msgs,
        max_wer=cfg.max_wer,
    )

    # WER quality gate (frozen shared scorer — training/benchmarks methodology).
    wer_cache: dict[tuple[str, str], tuple[float, int, int]] = {}
    tot_err = tot_ref = 0
    for r, a in zip(results, assets):
        r.max_wer = _asset_max_wer(a, cfg.max_wer)
        if r.got_text is None:
            continue
        score = _score_asset_wer(a["transcription"], r.got_text)
        wer_cache[(a["transcription"], r.got_text)] = score
        wer, err, nref = score
        r.wer = round(wer, 4)
        r.wer_over = wer > r.max_wer
        tot_err += err
        tot_ref += nref
    report.corpus_word_errors = tot_err
    report.corpus_ref_words = tot_ref
    report.corpus_wer = round(tot_err / tot_ref, 4) if tot_ref else 0.0

    if cfg.update:
        _maybe_update(report, cfg, assets, res, wer_cache=wer_cache)

    return report


def _maybe_update(
    report: RegressReport,
    cfg: RegressConfig,
    assets: list[dict[str, Any]],
    res: HarnessResult,
    *,
    wer_cache: dict[tuple[str, str], tuple[float, int, int]] | None = None,
) -> None:
    """Re-baseline the manifest from a structurally clean run (``--update``).

    Refuses on any error frame, drop, or final-count mismatch (replay order
    is FIFO — final *i* is asset *i* — but a broken run must not rewrite
    goldens), and refuses to enshrine any decode whose WER vs ground truth
    exceeds the bound.
    """
    if report.harness_errors or report.harness_drops:
        _LOG.warning("regress --update refused: run had errors/drops")
        return
    if len(res.final_texts) != len(assets):
        _LOG.warning(
            "regress --update refused: %d final(s) for %d asset(s)",
            len(res.final_texts),
            len(assets),
        )
        return
    cache = wer_cache if wer_cache is not None else {}
    new_texts: list[str] = []
    new_wers: list[float] = []
    tot_err = tot_ref = 0
    for a, final in zip(assets, res.final_texts):
        key = (a["transcription"], final)
        score = cache.get(key)
        if score is None:
            score = _score_asset_wer(a["transcription"], final)
            cache[key] = score
        wer, err, nref = score
        bound = _asset_max_wer(a, cfg.max_wer)
        if wer > bound:
            _LOG.warning(
                "regress --update refused: %s decode WER %.4f > %.4f",
                a["file"],
                wer,
                bound,
            )
            return
        new_texts.append(final)
        new_wers.append(round(wer, 4))
        tot_err += err
        tot_ref += nref
    update_manifest(Path(cfg.manifest_path), assets, new_texts, new_wers)
    report.updated = True
    report.rescored = sum(
        1
        for a, t, w in zip(assets, new_texts, new_wers)
        if a.get("expected_text") != t or a.get("wer_vs_truth") != w
    )
    report.results = [
        RegressAssetResult(
            file=a["file"],
            status="match",
            expected_text=t,
            got_text=t,
            wer=w,
            stored_wer=w,
            wer_over=False,
            max_wer=_asset_max_wer(a, cfg.max_wer),
        )
        for a, t, w in zip(assets, new_texts, new_wers)
    ]
    report.unexpected_finals = []
    report.corpus_word_errors = tot_err
    report.corpus_ref_words = tot_ref
    report.corpus_wer = round(tot_err / tot_ref, 4) if tot_ref else 0.0


def update_manifest(
    manifest_path: Path,
    assets: list[dict[str, Any]],
    new_texts: list[str],
    new_wers: list[float],
) -> None:
    """Rewrite ``expected_text``/``wer_vs_truth`` in the manifest JSON.

    Only those two keys per asset are touched (everything else — notes, pads,
    validation history — is preserved verbatim); the file keeps its 2-space
    indent / UTF-8 layout.
    """
    path = Path(manifest_path)
    data = json.loads(path.read_text(encoding="utf-8"))
    touched = 0
    if (
        isinstance(data, dict)
        and "assets" not in data
        and all(k in data for k in ("file", "transcription", "expected_text"))
    ):
        text, wer = new_texts[0], new_wers[0]
        if data.get("expected_text") != text or data.get("wer_vs_truth") != wer:
            touched += 1
        data["expected_text"] = text
        data["wer_vs_truth"] = wer
    else:
        entries = data.get("assets", [])
        if len(entries) == len(assets) and all(
            e.get("file") == a["file"] for e, a in zip(entries, assets)
        ):
            for entry, text, wer in zip(entries, new_texts, new_wers):
                if entry.get("expected_text") != text or entry.get("wer_vs_truth") != wer:
                    touched += 1
                entry["expected_text"] = text
                entry["wer_vs_truth"] = wer
        else:
            by_file = {a["file"]: (t, w) for a, t, w in zip(assets, new_texts, new_wers)}
            for entry in entries:
                pair = by_file.get(entry.get("file"))
                if pair is None:
                    continue
                text, wer = pair
                if entry.get("expected_text") != text or entry.get("wer_vs_truth") != wer:
                    touched += 1
                entry["expected_text"] = text
                entry["wer_vs_truth"] = wer
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    tmp.replace(path)
    _LOG.info("regress --update: rewrote %s (%d asset(s) changed)", path, touched)


# ---------------------------------------------------------------------------
# reporting + CLI
# ---------------------------------------------------------------------------


def format_regress_report(report: RegressReport) -> str:
    """Human-readable end-of-run summary (stdout)."""
    lines = [
        f"atcaption-harness regress: {len(report.results)} asset(s) — {report.manifest_path}",
    ]
    for r in report.results:
        wer = f"{r.wer:.4f}" if r.wer is not None else "  n/a "
        if r.status == "match" and r.wer_over:
            lines.append(f"  FAIL! {r.file:<52} wer {wer} (> {r.max_wer:.2f})")
        elif r.status == "match":
            lines.append(f"  ok    {r.file:<52} wer {wer} (≤ {r.max_wer:.2f})")
        else:  # missing — no final matched this asset's golden
            lines.append(f"  FAIL  {r.file:<52} no final matched (missing utterance)")
    for f in report.unexpected_finals:
        lines.append(f"  FAIL  unexpected final: {f[:72]}")
    if report.harness_errors:
        lines.append(f"  FAIL  harness errors: {report.harness_errors}")
        for msg in report.error_msgs[:5]:
            lines.append(f"        {msg}")
    if report.harness_drops:
        lines.append(f"  FAIL  dropped utterances: {report.harness_drops}")
    lines.append(
        f"  corpus wer : {report.corpus_wer:.4f} "
        f"({report.corpus_word_errors} word errors / {report.corpus_ref_words} ref words) · "
        f"exact {report.matched}/{len(report.results)}"
    )
    if report.updated:
        lines.append(f"  verdict    : RE-BASELINED — manifest updated ({report.rescored} asset(s) changed)")
    elif report.passed:
        lines.append(f"  verdict    : PASS — {report.matched}/{len(report.results)} goldens reproduced")
    else:
        bad = sum(1 for r in report.results if r.status != "match" or r.wer_over)
        reasons: list[str] = []
        if bad:
            reasons.append(f"{bad} asset(s) regressed")
        elif report.unexpected_finals:
            reasons.append(f"{len(report.unexpected_finals)} unexpected final(s)")
        if report.harness_errors:
            reasons.append(f"{report.harness_errors} error(s)")
        if report.harness_drops:
            reasons.append(f"{report.harness_drops} drop(s)")
        detail = ", ".join(reasons) or "regression check failed"
        lines.append(f"  verdict    : FAIL — {detail}")
    return "\n".join(lines)


def build_regress_parser():
    p = argparse.ArgumentParser(
        prog="atcaption-harness regress",
        description=(
            "Deterministic regression suite (P2.3/§11.2): replay a manifest's assets through the "
            "real pipeline; exit non-zero when any final differs from its stored golden or any "
            "WER-vs-truth exceeds the bound."
        ),
    )
    p.add_argument(
        "--manifest",
        type=Path,
        default=_DEFAULT_MANIFEST,
        help="regression manifest JSON (default: the committed tests/assets/atc manifest)",
    )
    p.add_argument(
        "--max-wer",
        type=float,
        default=_DEFAULT_MAX_WER,
        help=f"global per-clip WER bound vs ground truth (default: {_DEFAULT_MAX_WER}; "
             "a manifest asset may override with its own 'max_wer' field)",
    )
    p.add_argument(
        "--pacing",
        default="fast",
        help="replay pacing (default 'fast' — transcripts are pace-invariant; '1.0' for a wall-clock run)",
    )
    p.add_argument(
        "--update",
        action="store_true",
        help="re-baseline the manifest from this run (clean runs only; refuses WER-over-bound decodes)",
    )
    p.add_argument(
        "--json-out",
        type=Path,
        default=None,
        metavar="FILE",
        help="also write the full report as JSON here",
    )
    p.add_argument("--config", type=Path, default=None, help="settings JSON (default: user config)")
    p.add_argument("--model", type=Path, default=None, help="model GGUF (default: config)")
    p.add_argument("--crispasr-bin", type=Path, default=None, help="crispasr binary path")
    p.add_argument("--log-level", default="info", choices=("debug", "info", "warning", "error"))
    return p


def regress_main(argv: list[str] | None = None) -> int:
    """CLI entry for ``atcaption-harness regress`` (dispatched from harness.main)."""
    args = build_regress_parser().parse_args(argv)
    logging.basicConfig(
        level=getattr(logging, args.log_level.upper(), logging.INFO),
        format="%(levelname)s %(name)s: %(message)s",
        stream=sys.stderr,
    )
    try:
        pacing = parse_pacing(args.pacing)
        cfg = RegressConfig(
            manifest_path=args.manifest,
            max_wer=args.max_wer,
            pacing=pacing,
            update=args.update,
            config_path=args.config,
            model=args.model,
            crispasr_bin=args.crispasr_bin,
        )
        report = run_regress(cfg)
    except RegressError as exc:
        print(f"atcaption-harness regress: error: {exc}", file=sys.stderr)
        return 2
    except HarnessError as exc:
        print(f"atcaption-harness regress: error: {exc}", file=sys.stderr)
        return 2
    except Exception as exc:  # noqa: BLE001 — CLI: clean report, traceback already logged
        _LOG.exception("regress failed")
        print(f"atcaption-harness regress: error: {exc}", file=sys.stderr)
        return 1

    print(format_regress_report(report))
    if args.json_out is not None:
        try:
            args.json_out.parent.mkdir(parents=True, exist_ok=True)
            args.json_out.write_text(
                json.dumps(report.to_json(), indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
            )
        except OSError as exc:
            print(f"atcaption-harness regress: error: cannot write {args.json_out}: {exc}", file=sys.stderr)
            return 1

    if report.updated:
        return 0
    return 0 if report.passed else 1


if __name__ == "__main__":
    sys.exit(regress_main())