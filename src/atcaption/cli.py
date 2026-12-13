"""Production CLI entry point (shared ``atcaption`` package).

This is the production surface: batch transcription with the CrispASR product
backend over segmented clips. It has exactly one subcommand and depends on
nothing outside this package.

The dev-time data harnessing + model training pipeline (segment, captions,
compare, package, audit, eval, train, export, benchmark) is a separate CLI in
the ``atcaption-training`` distribution (console script ``atcaption-train``).
This package never imports it; the dependency runs one way only
(training -> shared).
"""

from __future__ import annotations

import argparse
from pathlib import Path

from atcaption.manifest_jobs import run_manifest_transcription
from atcaption.transcribers import create_transcriber, resolve_beam_size


def _cmd_transcribe(args: argparse.Namespace) -> None:
    run_manifest_transcription(
        args.manifest,
        args.backend,
        args.model,
        make_transcriber=lambda: create_transcriber(
            backend=args.backend,
            model=args.model,
            models_dir=args.models_dir,
            device=args.device,
            beam_size=resolve_beam_size(args.beam_size, args.backend),
            transcript_mode=args.transcript_mode,
            hotwords=args.hotwords,
            hotwords_files=args.hotwords_file,
        ),
        out=args.out,
        airport=args.airport,
        facility=args.facility,
        start_sec=args.start_sec,
        end_sec=args.end_sec,
        clip_id=args.clip_id,
        limit=args.limit,
        sample_evenly=args.sample_evenly,
        resume=args.resume,
        prompt=args.prompt,
        post_normalize=args.post_normalize,
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="atcaption",
        description="ATC transcription CLI (production backend; dev pipeline: atcaption-train)",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    # transcribe (product inference over segmented clips)
    p_tr = subparsers.add_parser(
        "transcribe", help="Run the product transcription backend (CrispASR) over segmented clips"
    )
    p_tr.add_argument("--manifest", type=Path, default=Path("training/staging/segments_manifest.csv"))
    p_tr.add_argument(
        "--backend",
        required=True,
        choices=["crispasr"],
        help="Production backend (teacher backends for draft labeling: use atcaption-train transcribe)",
    )
    p_tr.add_argument("--model", required=True, help="CrispASR GGUF model path")
    p_tr.add_argument("--out", type=Path, default=None, help="Output draft CSV path")
    p_tr.add_argument("--airport", action="append", help="Filter clips by airport code (repeatable)")
    p_tr.add_argument("--facility", action="append", help="Filter clips by facility (e.g., Twr, Gnd)")
    p_tr.add_argument("--start-sec", type=float, default=None, help="Keep clips overlapping >= start_sec")
    p_tr.add_argument("--end-sec", type=float, default=None, help="Keep clips overlapping <= end_sec")
    p_tr.add_argument("--clip-id", action="append", help="Filter specific clip_id(s) (repeatable)")
    p_tr.add_argument("--limit", type=int, default=None, help="Maximum number of clips to transcribe")
    p_tr.add_argument("--sample-evenly", action="store_true", help="Spread --limit evenly across source files")
    p_tr.add_argument("--resume", action="store_true", help="Skip clip_ids already present in --out")
    p_tr.add_argument("--prompt", type=str, default=None, help="Override automatic airport initial prompt")
    p_tr.add_argument("--models-dir", type=Path, default=Path("models"), help="Cache directory for models")
    p_tr.add_argument("--device", type=str, default="cpu", help="Inference device")
    p_tr.add_argument("--beam-size", type=int, default=None,
                      help="Beam width (default: 1 - hotwords require greedy decoding)")
    p_tr.add_argument(
        "--transcript-mode",
        choices=("verbatim", "clean"),
        default="clean",
        help="Cohere Transcribe output mode: clean (default, matches v7) or verbatim",
    )
    p_tr.add_argument("--hotwords", type=str, default=None,
                      help="Comma-separated hotwords for CrispASR greedy decoding biasing")
    p_tr.add_argument("--hotwords-file", type=Path, action="append", default=None,
                      help="Hotword file(s), one phrase per line (requires --beam-size 1). "
                           "Repeatable: files are concatenated (e.g. generic ATC base + airport overlay)")
    p_tr.add_argument("--post-normalize", action="store_true",
                      help="Apply the production output post-processor (ATC spoken-number conversion + "
                           "known mishearing fixes, lowercased) to normalized_transcription; "
                           "draft_transcription stays raw")
    p_tr.set_defaults(func=_cmd_transcribe)

    return parser


def main() -> None:
    parser = build_parser()
    args = parser.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
