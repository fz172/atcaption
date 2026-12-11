"""Rescore a saved prediction CSV against a frozen gold CSV.

The live scorer applies ATC-domain harmonization (``normalize_atc``) inside the
shared scoring path. Two methodologies exist in this repo:

- **Frozen baseline methodology** (no harmonization): the original
  ``baselines/*.json`` reports. Reproduce with ``--raw``.
- **Current scorer methodology** (harmonization on, the default): the
  ``baselines/normalized/*.json`` reports.

Usage (from the repo root):

    # v6 model's own output, frozen-baseline methodology
    .venv-cohere/bin/python training/scripts/rescore_pred.py \
        --gold training/benchmarks/liveatc_kpao/gold.csv \
        --pred training/benchmarks/liveatc_kpao/baselines/atc_v6_cohere_q8_clean_kpao.csv \
        --raw \
        --json-out training/benchmarks/liveatc_kpao/baselines/atc_v6_cohere_q8_clean_kpao.json

    # same predictions, with ATC post-processing scored in (default)
    .venv-cohere/bin/python training/scripts/rescore_pred.py \
        --gold training/benchmarks/liveatc_kpao/gold.csv \
        --pred training/benchmarks/liveatc_kpao/baselines/atc_v6_cohere_q8_clean_kpao.csv \
        --json-out training/benchmarks/liveatc_kpao/baselines/normalized/atc_v6_cohere_q8_clean_kpao.json
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

# Make the repo-root ``training`` package and the local ``src`` importable when
# run directly (training/scripts/rescore_pred.py -> training -> repo root).
_REPO_ROOT = Path(__file__).resolve().parents[2]
for _p in (str(_REPO_ROOT), str(_REPO_ROOT / "src")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from training.eval import atc_normalization, evaluate_predictions, format_eval_report, write_eval_json


def main() -> None:
    parser = argparse.ArgumentParser(
        prog="rescore_pred",
        description="Score a prediction CSV with or without ATC-domain harmonization",
    )
    parser.add_argument("--gold", type=Path, required=True, help="Audited gold CSV")
    parser.add_argument("--pred", type=Path, required=True, help="Prediction CSV with clip_id + transcription columns")
    parser.add_argument("--pred-col", type=str, default=None,
                        help="Column holding the hypothesis text (default: auto-detect)")
    parser.add_argument("--raw", action="store_true",
                        help="Frozen-baseline methodology: skip normalize_atc harmonization")
    parser.add_argument("--json-out", type=Path, default=None)
    parser.add_argument("--show-errors", type=int, default=10)
    args = parser.parse_args()

    mode = "raw (no normalize_atc)" if args.raw else "ATC-harmonized (current scorer)"
    print(f"Rescoring {args.pred} | methodology: {mode}")
    with atc_normalization(enabled=not args.raw):
        report = evaluate_predictions(
            gold_csv=args.gold,
            pred_csv=args.pred,
            pred_col=args.pred_col,
        )
    print(format_eval_report(report, show_errors=args.show_errors))
    if args.json_out is not None:
        write_eval_json(report, args.json_out)
        print(f"JSON report written to: {args.json_out}")


if __name__ == "__main__":
    main()
