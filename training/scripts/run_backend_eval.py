"""Run a frozen-benchmark eval with any pluggable backend, minimal dependencies.

This runner uses the exact same ``evaluate_backend`` scoring path as the CLI
``eval`` subcommand (WER / number-error / callsign metrics, pred CSV + JSON
report) but pulls it from the ``training`` package directly, so lightweight
inference environments (e.g. the Cohere Transcribe backend, which needs a
transformers 5.x venv) do not have to import the heavier CLI surface.

Usage (from the repo root, with the target venv's python):

    .venv-cohere/bin/python training/scripts/run_backend_eval.py \
        --gold training/benchmarks/liveatc_kpao/gold.csv \
        --backend cohere-transcribe \
        --model CohereLabs/cohere-transcribe-2.0-nano \
        --device mps \
        --save-pred training/benchmarks/liveatc_kpao/baselines/cohere_nano_kpao.csv \
        --json-out training/benchmarks/liveatc_kpao/baselines/cohere_nano_kpao.json
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

# Make the repo-root ``training`` package and the local ``src`` importable when
# run directly (training/scripts/run_backend_eval.py -> training -> repo root).
_REPO_ROOT = Path(__file__).resolve().parents[2]
for _p in (str(_REPO_ROOT), str(_REPO_ROOT / "src")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from training.eval import evaluate_backend, format_eval_report, write_eval_json


def main() -> None:
    parser = argparse.ArgumentParser(
        prog="run_backend_eval",
        description="Evaluate a transcription backend against an audited gold CSV",
    )
    parser.add_argument("--gold", type=Path, required=True, help="Audited gold CSV")
    parser.add_argument("--backend", required=True, help="Backend name (see create_transcriber)")
    parser.add_argument("--model", required=True, help="Model ID / local path for the backend")
    parser.add_argument("--device", type=str, default="cpu")
    parser.add_argument("--compute-type", type=str, default="int8")
    parser.add_argument("--beam-size", type=int, default=None,
                        help="Beam width (default: 1 for crispasr - hotwords require greedy; 5 otherwise)")
    parser.add_argument("--transcript-mode", type=str, default="verbatim",
                        help="Cohere Transcribe output mode: verbatim or clean")
    parser.add_argument("--hotwords", type=str, default=None,
                        help="Comma-separated hotwords for CrispASR greedy decoding biasing")
    parser.add_argument("--hotwords-file", type=Path, action="append", default=None,
                        help="Hotword file(s), one phrase per line (CrispASR; requires --beam-size 1). "
                             "Repeatable: files are concatenated (e.g. generic ATC base + airport overlay)")
    parser.add_argument("--airport", type=str, default=None)
    parser.add_argument("--prompt", type=str, default=None)
    parser.add_argument("--staging-dir", type=Path, default=None)
    parser.add_argument("--save-pred", type=Path, default=None)
    parser.add_argument("--json-out", type=Path, default=None)
    parser.add_argument("--show-errors", type=int, default=10)
    args = parser.parse_args()

    # crispasr defaults to greedy (hotwords require beam 1); other backends keep beam 5.
    beam_size = args.beam_size
    if beam_size is None:
        beam_size = 1 if args.backend.strip().lower() == "crispasr" else 5

    report = evaluate_backend(
        gold_csv=args.gold,
        backend=args.backend,
        model=args.model,
        staging_dir=args.staging_dir,
        airport=args.airport,
        prompt=args.prompt,
        device=args.device,
        compute_type=args.compute_type,
        beam_size=beam_size,
        save_pred=args.save_pred,
        transcript_mode=args.transcript_mode,
        hotwords=args.hotwords,
        hotwords_files=args.hotwords_file,
    )
    print(format_eval_report(report, show_errors=args.show_errors))
    if args.json_out is not None:
        write_eval_json(report, args.json_out)
        print(f"JSON report written to: {args.json_out}")


if __name__ == "__main__":
    main()
