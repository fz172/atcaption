"""Compare eval JSON reports across benchmarks in a markdown table.

Reads the JSON reports written by ``evaluate_backend`` (one per
model/benchmark pair) and prints a side-by-side table of WER, callsign
accuracy, number error rate, exact-match rate, and average latency.

Usage:
    .venv/bin/python training/scripts/compare_benchmarks.py \
        training/benchmarks/liveatc_kpao/baselines/*.json \
        training/benchmarks/cockpit_e16/baselines/*.json
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path


def _fmt_pct(value: object) -> str:
    return f"{value * 100:.1f}%" if isinstance(value, (int, float)) else "—"


def _fmt_sec(value: object) -> str:
    return f"{value:.2f}s" if isinstance(value, (int, float)) else "—"


def _label_for(path: Path) -> str:
    """Derive a readable model label from the baseline filename."""
    stem = path.stem
    # Strip benchmark suffix (_kpao / _e16) and prompt marker (_default)
    for suffix in ("_kpao_default", "_e16_default", "_kpao", "_e16", "_default"):
        if stem.endswith(suffix):
            stem = stem[: -len(suffix)]
            break
    return stem.replace("_", " ")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("reports", type=Path, nargs="+", help="Eval JSON report paths")
    parser.add_argument(
        "--group-by",
        choices=["benchmark", "model"],
        default="benchmark",
        help="benchmark: one table per benchmark (default); model: one table per model",
    )
    args = parser.parse_args()

    # group: benchmark_key -> model_label -> report dict
    grouped: dict[str, dict[str, dict]] = {}
    for path in args.reports:
        report = json.loads(path.read_text())
        gold = Path(report.get("gold_csv", "")).parent.name or "unknown"
        grouped.setdefault(gold, {})[_label_for(path)] = report

    if args.group_by == "model":
        # Transpose: model -> benchmark -> report
        by_model: dict[str, dict[str, dict]] = {}
        for bench, models in grouped.items():
            for model, report in models.items():
                by_model.setdefault(model, {})[bench] = report
        grouped = {m: {b: r for b, r in ms.items()} for m, ms in by_model.items()}

    header = f"| {'model':<28} | {'WER':>6} | {'callsign':>8} | {'num-err':>7} | {'exact':>6} | {'latency':>7} |"
    sep = "|" + "-" * 30 + "|" + "-" * 8 + "|" + "-" * 10 + "|" + "-" * 9 + "|" + "-" * 8 + "|" + "-" * 9 + "|"
    for group, entries in grouped.items():
        print(f"\n### {group}\n")
        print(header)
        print(sep)
        for model, report in sorted(entries.items()):
            row = (
                f"| {model:<28} "
                f"| {_fmt_pct(report.get('wer')):>6} "
                f"| {_fmt_pct(report.get('callsign_accuracy')):>8} "
                f"| {_fmt_pct(report.get('number_error_rate')):>7} "
                f"| {_fmt_pct(report.get('exact_clips', 0) / max(report.get('clips_evaluated', 1), 1)) if report.get('clips_evaluated') else '—':>6} "
                f"| {_fmt_sec(report.get('avg_latency_sec')):>7} |"
            )
            print(row)
        print(f"\n_clips: {next(iter(entries.values())).get('clips_evaluated', '?')}_")


if __name__ == "__main__":
    main()
