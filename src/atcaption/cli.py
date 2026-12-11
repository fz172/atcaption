"""CLI entry point for the ATCaption LiveATC data harnessing pipeline."""

from __future__ import annotations

import argparse
import csv
from collections import defaultdict
from pathlib import Path

from tqdm import tqdm

# Shared (production + training) modules.
from atcaption.metadata import DRAFT_FIELDNAMES, get_prompt_for_airport
from atcaption.normalize import normalize_transcript, post_normalize_transcript
from atcaption.transcribers import create_transcriber


def _require_training() -> None:
    """Make the dev-only ``training`` package importable for a subcommand.

    Training-only subcommands (segment, captions, package, audit, eval, train,
    export, benchmark) live in the repository-root ``training/`` package, which
    is intentionally not part of the installable shared package. This adds the
    repo root to ``sys.path`` so those subcommands work in a dev checkout and
    fail loudly (not at import time) in a production install that lacks it.
    """
    from atcaption._training_paths import ensure_training_on_path

    ensure_training_on_path()


def _select_evenly_across_sources(rows: list[dict[str, str]], limit: int) -> list[dict[str, str]]:
    """Select up to `limit` rows distributed evenly across source files."""
    if limit <= 0 or limit >= len(rows):
        return rows

    by_source: dict[str, list[dict[str, str]]] = defaultdict(list)
    for row in rows:
        by_source[row["source_file"]].append(row)

    sources = sorted(by_source.keys())
    selected: list[dict[str, str]] = []
    # Allocate proportional/round-robin slots per source file, picking evenly spaced indices
    base_quota = max(1, limit // len(sources))
    remainder = max(0, limit - base_quota * len(sources))

    for idx, src in enumerate(sources):
        src_rows = by_source[src]
        quota = base_quota + (1 if idx < remainder else 0)
        quota = min(quota, len(src_rows))
        if quota == len(src_rows):
            picks = src_rows
        elif quota == 1:
            picks = [src_rows[len(src_rows) // 2]]
        else:
            step = (len(src_rows) - 1) / (quota - 1)
            picks = [src_rows[round(i * step)] for i in range(quota)]
        selected.extend(picks)

    return selected[:limit]


def _cmd_segment(args: argparse.Namespace) -> None:
    _require_training()
    from training.segmenter import SegmenterConfig, segment_audio_files, segment_raw_directory

    cfg = SegmenterConfig(
        vad_threshold=args.vad_threshold,
        min_speech_ms=args.min_speech_ms,
        min_silence_ms=args.min_silence_ms,
        speech_pad_ms=args.speech_pad_ms,
        min_clip_sec=args.min_clip_sec,
        max_clip_sec=args.max_clip_sec,
    )
    processed_dir = None if args.keep_raw else args.processed_dir
    append_manifest = not args.overwrite_manifest
    if args.input_file:
        missing = [p for p in args.input_file if not p.exists()]
        if missing:
            raise FileNotFoundError(f"Input file(s) not found: {missing}")
        segment_audio_files(
            audio_files=args.input_file,
            out_dir=args.out_dir,
            config=cfg,
            processed_dir=processed_dir,
            append_manifest=append_manifest,
        )
    else:
        airports = {a.upper() for a in args.airport} if args.airport else None
        segment_raw_directory(
            raw_dir=args.raw_dir,
            out_dir=args.out_dir,
            config=cfg,
            airports=airports,
            processed_dir=processed_dir,
            append_manifest=append_manifest,
        )


def _resolve_beam_size(beam_size: int | None, backend: str | None) -> int:
    """Per-backend beam default.

    CrispASR defaults to greedy (1): hotword biasing is disabled under beam
    search, and greedy is ~2x faster with ~0 WER cost for Cohere CT2. Other
    backends keep the historical beam-5 default.
    """
    if beam_size is not None:
        return beam_size
    return 1 if (backend or "").strip().lower() == "crispasr" else 5


def _cmd_transcribe(args: argparse.Namespace) -> None:
    if not args.manifest.exists():
        raise FileNotFoundError(f"Manifest not found: {args.manifest}")

    with open(args.manifest, newline="", encoding="utf-8") as f:
        rows = list(csv.DictReader(f))

    if args.airport:
        target_airports = {a.upper() for a in args.airport}
        rows = [r for r in rows if r["airport"].upper() in target_airports]
    if args.facility:
        target_facilities = {fac.lower() for fac in args.facility}
        rows = [r for r in rows if r["facility"].lower() in target_facilities]
    if args.start_sec is not None:
        start_ms = int(round(args.start_sec * 1000.0))
        rows = [r for r in rows if int(r["end_ms"]) >= start_ms]
    if args.end_sec is not None:
        end_ms = int(round(args.end_sec * 1000.0))
        rows = [r for r in rows if int(r["start_ms"]) <= end_ms]
    if args.clip_id:
        target_ids = set(args.clip_id)
        rows = [r for r in rows if r["clip_id"] in target_ids]

    if not rows:
        raise ValueError("No manifest rows match the specified --airport / --facility filters.")

    if args.limit is not None:
        if args.sample_evenly:
            rows = _select_evenly_across_sources(rows, args.limit)
        else:
            rows = rows[: args.limit]

    staging_root = args.manifest.parent
    out_csv = args.out or (staging_root / "drafts" / f"{args.backend}_{args.model.replace('/', '__')}.csv")
    out_csv.parent.mkdir(parents=True, exist_ok=True)

    done_ids: set[str] = set()
    existing_rows: list[dict[str, str]] = []
    if args.resume and out_csv.exists():
        with open(out_csv, newline="", encoding="utf-8") as f:
            existing_rows = list(csv.DictReader(f))
        done_ids = {r["clip_id"] for r in existing_rows}
        rows = [r for r in rows if r["clip_id"] not in done_ids]
        print(f"Resuming: {len(done_ids)} clips already completed, {len(rows)} remaining.")

    if not rows:
        print(f"All selected clips are already present in {out_csv}")
        return

    transcriber = create_transcriber(
        backend=args.backend,
        model=args.model,
        models_dir=args.models_dir,
        device=args.device,
        compute_type=args.compute_type,
        beam_size=_resolve_beam_size(args.beam_size, args.backend),
        hotwords=args.hotwords,
        hotwords_files=args.hotwords_file,
    )

    write_mode = "a" if (args.resume and out_csv.exists() and existing_rows) else "w"
    with open(out_csv, write_mode, newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=DRAFT_FIELDNAMES)
        if write_mode == "w":
            writer.writeheader()

        latencies: list[float] = []
        non_empty = 0
        for row in tqdm(rows, desc=f"Transcribing ({args.backend})"):
            wav_path = Path(row["wav_path"])
            if not wav_path.is_absolute():
                wav_path = staging_root / wav_path

            prompt = get_prompt_for_airport(row["airport"], custom_prompt=args.prompt)
            result = transcriber.transcribe(wav_path, prompt=prompt)
            norm = post_normalize_transcript(result.text) if args.post_normalize else normalize_transcript(result.text)
            if norm:
                non_empty += 1
            latencies.append(result.latency_sec)

            writer.writerow(
                {
                    "clip_id": row["clip_id"],
                    "wav_path": row["wav_path"],
                    "source_file": row["source_file"],
                    "airport": row["airport"],
                    "facility": row["facility"],
                    "recording_date": row["recording_date"],
                    "utc_time": row["utc_time"],
                    "start_ms": row["start_ms"],
                    "end_ms": row["end_ms"],
                    "duration_sec": row["duration_sec"],
                    "backend": result.backend,
                    "model_id": result.model_id,
                    "draft_transcription": result.text,
                    "normalized_transcription": norm,
                    "avg_logprob": "" if result.avg_logprob is None else result.avg_logprob,
                    "no_speech_prob": "" if result.no_speech_prob is None else result.no_speech_prob,
                    "compression_ratio": "" if result.compression_ratio is None else result.compression_ratio,
                    "latency_sec": result.latency_sec,
                    "audit_status": "pending",
                }
            )
            f.flush()

    mean_lat = sum(latencies) / len(latencies)
    print(f"\nCompleted {len(rows)} clips ({non_empty} non-empty transcripts).")
    print(f"Average latency: {mean_lat:.2f}s/clip | Output CSV: {out_csv}")


def _cmd_captions(args: argparse.Namespace) -> None:
    _require_training()
    from training.captions import (
        caption_reference_rows,
        normalize_caption_text,
        parse_caption_lines,
        write_merged_csv,
    )

    if not args.input.exists():
        raise FileNotFoundError(f"Caption file not found: {args.input}")

    text = args.input.read_text(encoding="utf-8")
    expand_codes = [code for code in args.expand_codes.split(",") if code.strip()]
    normalized = normalize_caption_text(text, expand_codes=expand_codes)

    if not args.no_normalize_md:
        out_md = args.out_md or args.input.with_name(f"{args.input.stem}-normalized.md")
        out_md.write_text(normalized, encoding="utf-8")
        print(f"Normalized captions written to {out_md}")

    if args.manifest is None:
        return

    if not args.manifest.exists():
        raise FileNotFoundError(f"Manifest not found: {args.manifest}")
    with open(args.manifest, newline="", encoding="utf-8") as f:
        manifest_rows = list(csv.DictReader(f))
    if args.source_match:
        manifest_rows = [row for row in manifest_rows if args.source_match in row["source_file"]]
    if not manifest_rows:
        raise ValueError(f"No manifest rows match --source-match {args.source_match!r}")

    caption_lines = parse_caption_lines(normalized)
    rows = caption_reference_rows(
        caption_lines,
        manifest_rows,
        model_id=args.input.stem,
        offset_sec=args.offset_sec,
    )
    out_csv = args.out_csv or (args.manifest.parent / "drafts" / "captions_reference.csv")
    added = write_merged_csv(out_csv, rows)
    covered = sum(1 for row in rows if row["normalized_transcription"].strip())
    print(
        f"Caption reference CSV: {out_csv} "
        f"({len(rows)} clips, {covered} with caption coverage, {added} new clip_ids)"
    )


def _cmd_compare(args: argparse.Namespace) -> None:
    with open(args.csv_a, newline="", encoding="utf-8") as fa:
        rows_a = {r["clip_id"]: r for r in csv.DictReader(fa)}
    with open(args.csv_b, newline="", encoding="utf-8") as fb:
        rows_b = {r["clip_id"]: r for r in csv.DictReader(fb)}

    shared_ids = [cid for cid in rows_a if cid in rows_b]
    if args.limit:
        shared_ids = shared_ids[: args.limit]

    if not shared_ids:
        print("No overlapping clip_ids found between the two CSV files.")
        return

    exact_matches = 0
    for cid in shared_ids:
        ra = rows_a[cid]
        rb = rows_b[cid]
        ta = ra.get("normalized_transcription", "")
        tb = rb.get("normalized_transcription", "")
        if ta == tb:
            exact_matches += 1
        print(f"[{cid}] ({ra['duration_sec']}s)")
        print(f"  A ({ra['backend']}:{ra['model_id']} | {ra['latency_sec']}s): {ta}")
        print(f"  B ({rb['backend']}:{rb['model_id']} | {rb['latency_sec']}s): {tb}")
    print(f"\nCompared {len(shared_ids)} clips | Exact normalized matches: {exact_matches}/{len(shared_ids)}")


def _cmd_package(args: argparse.Namespace) -> None:
    _require_training()
    from training.packager import package_dataset

    summary = package_dataset(
        input_csv=args.input,
        staging_dir=args.staging_dir,
        out_dir=args.out_dir,
        test_ratio=args.test_ratio,
    )
    print(
        f"Packaged AudioFolder at {args.out_dir}: "
        f"{summary['train_clips']} train + {summary['test_clips']} test = "
        f"{summary['total_clips']} clips ({summary['total_duration_sec'] / 60.0:.2f} min)"
    )


def _cmd_audit(args: argparse.Namespace) -> None:
    _require_training()
    from training.audit import run_audit_server

    run_audit_server(
        input_csv=args.input,
        out_csv=args.out,
        compare_csv=args.compare_csv,
        staging_dir=args.staging_dir,
        host=args.host,
        port=args.port,
        open_browser=not args.no_browser,
    )


def _cmd_eval(args: argparse.Namespace) -> None:
    _require_training()
    from training.eval import evaluate_backend, evaluate_predictions, format_eval_report, write_eval_json

    if args.backend:
        if not args.model:
            raise ValueError("--model is required when --backend is specified.")
        report = evaluate_backend(
            gold_csv=args.gold,
            backend=args.backend,
            model=args.model,
            staging_dir=args.staging_dir,
            airport=args.airport,
            prompt=args.prompt,
            models_dir=args.models_dir,
            device=args.device,
            compute_type=args.compute_type,
            beam_size=_resolve_beam_size(args.beam_size, args.backend),
            save_pred=args.save_pred,
            transcript_mode=args.transcript_mode,
            hotwords=args.hotwords,
            hotwords_files=args.hotwords_file,
            post_normalize=args.post_normalize,
        )
    else:
        report = evaluate_predictions(gold_csv=args.gold, pred_csv=args.pred)

    print(format_eval_report(report, show_errors=args.show_errors))
    if args.json_out is not None:
        write_eval_json(report, args.json_out)
        print(f"JSON report written to: {args.json_out}")


def _cmd_train(args: argparse.Namespace) -> None:
    _require_training()
    from training.train import TrainConfig, train_lora

    cfg = TrainConfig(
        base_model=args.base_model,
        out_dir=args.out_dir,
        epochs=args.epochs,
        max_steps=args.max_steps,
        batch_size=args.batch_size,
        grad_accum=args.grad_accum,
        learning_rate=args.lr,
        warmup_ratio=args.warmup_ratio,
        lora_r=args.lora_r,
        lora_alpha=args.lora_alpha,
        lora_dropout=args.lora_dropout,
        lora_targets=(
            [t.strip() for t in args.lora_targets.split(",") if t.strip()]
            if args.lora_targets
            else None
        ),
        seed=args.seed,
        language=args.language,
        transcript_mode=args.transcript_mode,
        max_clip_sec=args.max_clip_sec,
        export_ggml=not args.no_export_ggml,
        quantize=args.quantize,
        export_ct2=args.export_ct2,
        export_gguf=args.export_gguf,
        gguf_quantize=args.gguf_quantize,
        crispasr_dir=args.crispasr_dir,
    )
    train_lora(
        config=cfg,
        dataset_dir=args.dataset_dir,
        train_csv=args.train_csv,
        eval_csv=args.eval_csv,
        staging_dir=args.staging_dir,
    )


def _cmd_export(args: argparse.Namespace) -> None:
    _require_training()
    from training.export import export_hf_to_ct2, export_hf_to_ggml, quantize_ggml

    args.out_dir.mkdir(parents=True, exist_ok=True)
    use_f16 = not args.f32
    ggml_name = "ggml-model-f32.bin" if args.f32 else "ggml-model-f16.bin"
    ggml_path = export_hf_to_ggml(args.hf_dir, args.out_dir / ggml_name, use_f16=use_f16)
    print(f"Exported GGML model: {ggml_path}")

    qtype = args.quantize.strip().lower()
    if qtype and qtype != "none":
        q_path = quantize_ggml(ggml_path, args.out_dir / f"ggml-model-{qtype}.bin", qtype=qtype)
        print(f"Quantized GGML ({qtype}): {q_path}")

    if args.export_ct2:
        ct2_dir = export_hf_to_ct2(args.hf_dir, args.out_dir / "ct2_int8", quantization="int8")
        print(f"Exported CTranslate2 int8: {ct2_dir}")


def _cmd_benchmark(args: argparse.Namespace) -> None:
    _require_training()
    from training.eval import promote_benchmark

    summary = promote_benchmark(
        input_csv=args.input,
        out_dir=args.out_dir,
        staging_dir=args.staging_dir,
        baselines=args.baseline,
    )
    print(f"Promoted {summary['clips']} gold clips to {summary['gold_csv']}")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="atcaption", description="LiveATC training data harnessing CLI")
    subparsers = parser.add_subparsers(dest="command", required=True)

    # segment
    p_seg = subparsers.add_parser("segment", help="Decode raw audio and slice speech clips with Silero VAD")
    p_seg.add_argument("--raw-dir", type=Path, default=Path("training/raw"), help="Directory containing raw audio archives")
    p_seg.add_argument("--input-file", type=Path, action="append", help="Specific audio file(s) to segment (repeatable)")
    p_seg.add_argument("--out-dir", type=Path, default=Path("training/staging"), help="Staging output directory")
    p_seg.add_argument("--processed-dir", type=Path, default=Path("training/processed"), help="Move processed files here")
    p_seg.add_argument("--keep-raw", action="store_true", help="Keep source files in raw/ after segmentation")
    p_seg.add_argument("--overwrite-manifest", action="store_true", help="Overwrite segments_manifest.csv instead of appending")
    p_seg.add_argument("--airport", action="append", help="Filter by ICAO airport code (repeatable)")
    p_seg.add_argument("--vad-threshold", type=float, default=0.45)
    p_seg.add_argument("--min-speech-ms", type=int, default=600)
    p_seg.add_argument("--min-silence-ms", type=int, default=350)
    p_seg.add_argument("--speech-pad-ms", type=int, default=180)
    p_seg.add_argument("--min-clip-sec", type=float, default=1.0)
    p_seg.add_argument("--max-clip-sec", type=float, default=15.0)
    p_seg.set_defaults(func=_cmd_segment)

    # transcribe
    p_tr = subparsers.add_parser("transcribe", help="Run a pluggable transcription backend over segmented clips")
    p_tr.add_argument("--manifest", type=Path, default=Path("training/staging/segments_manifest.csv"))
    p_tr.add_argument(
        "--backend",
        required=True,
        choices=["faster-whisper", "gemini", "whisper-cpp", "moonshine", "cohere-transcribe", "crispasr"],
    )
    p_tr.add_argument("--model", required=True, help="HF repo ID, CT2 path, Whisper size, or Gemini model name")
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
    p_tr.add_argument("--models-dir", type=Path, default=Path("models"), help="Cache directory for CT2 models")
    p_tr.add_argument("--device", type=str, default="cpu", help="faster-whisper device (cpu/auto)")
    p_tr.add_argument("--compute-type", type=str, default="int8", help="faster-whisper compute/quantization type")
    p_tr.add_argument("--beam-size", type=int, default=None,
                      help="Beam width (default: 1 for crispasr - hotwords require greedy; 5 otherwise)")
    p_tr.add_argument("--hotwords", type=str, default=None,
                      help="Comma-separated hotwords for CrispASR greedy decoding biasing")
    p_tr.add_argument("--hotwords-file", type=Path, action="append", default=None,
                      help="Hotword file(s), one phrase per line (CrispASR; requires --beam-size 1). "
                           "Repeatable: files are concatenated (e.g. generic ATC base + airport overlay)")
    p_tr.add_argument("--post-normalize", action="store_true",
                      help="Apply the production output post-processor (ATC spoken-number conversion + "
                           "known mishearing fixes, lowercased) to normalized_transcription; "
                           "draft_transcription stays raw")

    # captions
    p_cap = subparsers.add_parser(
        "captions",
        help="Normalize YouTube auto-caption files and map them onto segmented clips for audit comparison",
    )
    p_cap.add_argument("--input", type=Path, required=True, help="Caption markdown file with [MM:SS] lines")
    p_cap.add_argument("--out-md", type=Path, default=None, help="Normalized caption markdown (default: <input stem>-normalized.md)")
    p_cap.add_argument("--expand-codes", type=str, default="", help="Comma-separated ICAO-style codes to expand to NATO phonetics (e.g., HPN,KHN)")
    p_cap.add_argument("--no-normalize-md", action="store_true", help="Skip writing the normalized markdown file")
    p_cap.add_argument("--manifest", type=Path, default=None, help="Segments manifest CSV; enables clip-mapped reference CSV output")
    p_cap.add_argument("--source-match", type=str, default="", help="Only manifest rows whose source_file contains this substring")
    p_cap.add_argument("--out-csv", type=Path, default=None, help="Clip-mapped caption reference CSV (default: <manifest parent>/drafts/captions_reference.csv)")
    p_cap.add_argument("--offset-sec", type=float, default=0.0, help="Caption timestamps run offset_sec ahead of clip time (clip_time = caption_time - offset)")
    p_cap.set_defaults(func=_cmd_captions)
    p_tr.set_defaults(func=_cmd_transcribe)

    # compare
    p_cmp = subparsers.add_parser("compare", help="Compare transcripts from two backend draft CSVs")
    p_cmp.add_argument("csv_a", type=Path)
    p_cmp.add_argument("csv_b", type=Path)
    p_cmp.add_argument("--limit", type=int, default=20)
    p_cmp.set_defaults(func=_cmd_compare)

    # package
    p_pkg = subparsers.add_parser("package", help="Package and QA-validate Hugging Face AudioFolder dataset")
    p_pkg.add_argument("--input", type=Path, required=True, help="Audited or draft CSV path")
    p_pkg.add_argument("--staging-dir", type=Path, default=Path("training/staging"))
    p_pkg.add_argument("--out-dir", type=Path, default=Path("releases/atc_lora_dataset_v1"))
    p_pkg.add_argument("--test-ratio", type=float, default=0.15)
    p_pkg.set_defaults(func=_cmd_package)

    # audit
    p_aud = subparsers.add_parser("audit", help="Launch local browser UI to listen and audit draft transcripts")
    p_aud.add_argument("--input", type=Path, required=True, help="Primary draft CSV path")
    p_aud.add_argument("--compare-csv", type=Path, default=None, help="Optional second draft CSV for comparison")
    p_aud.add_argument("--out", type=Path, default=None, help="Audited output CSV (auto-resumes if present)")
    p_aud.add_argument("--staging-dir", type=Path, default=None, help="Staging root containing wavs/ (auto-inferred)")
    p_aud.add_argument("--host", type=str, default="127.0.0.1")
    p_aud.add_argument("--port", type=int, default=8765)
    p_aud.add_argument("--no-browser", action="store_true", help="Do not auto-open browser window")
    p_aud.set_defaults(func=_cmd_audit)

    # eval
    p_eval = subparsers.add_parser("eval", help="Score predictions or run live backend eval against audited gold CSV")
    p_eval.add_argument("--gold", type=Path, required=True, help="Audited gold CSV (*_audited.csv)")
    p_eval.add_argument("--pred", type=Path, default=None, help="Existing prediction CSV (omit to score gold's draft)")
    p_eval.add_argument("--backend", choices=["faster-whisper", "gemini", "whisper-cpp", "moonshine", "cohere-transcribe", "crispasr"], default=None, help="Run backend live")
    p_eval.add_argument("--model", type=str, default=None, help="Model ID/size when --backend is set")
    p_eval.add_argument("--airport", type=str, default=None, help="Airport code for prompt lookup (e.g., E16, KPAO)")
    p_eval.add_argument("--prompt", type=str, default=None, help="Custom prompt override for live eval")
    p_eval.add_argument("--staging-dir", type=Path, default=None, help="Staging root containing wavs/ (auto-inferred)")
    p_eval.add_argument("--models-dir", type=Path, default=Path("models"), help="Cache directory for CT2 models")
    p_eval.add_argument("--device", type=str, default="cpu")
    p_eval.add_argument("--compute-type", type=str, default="int8")
    p_eval.add_argument("--beam-size", type=int, default=None,
                        help="Beam width (default: 1 for crispasr - hotwords require greedy; 5 otherwise)")
    p_eval.add_argument(
        "--transcript-mode", type=str, default="verbatim",
        help="Cohere Transcribe output mode: verbatim or clean (Cohere backends; ignored by others)",
    )
    p_eval.add_argument(
        "--hotwords", type=str, default=None,
        help="Comma-separated hotwords for CrispASR greedy decoding biasing (cohere_v2 GGUF)",
    )
    p_eval.add_argument(
        "--hotwords-file", type=Path, action="append", default=None,
        help="Hotword file(s), one phrase per line (CrispASR; requires --beam-size 1). "
             "Repeatable: files are concatenated (e.g. generic ATC base + airport overlay)",
    )
    p_eval.add_argument("--post-normalize", action="store_true",
                        help="Apply the production output post-processor (ATC spoken-number conversion + "
                             "known mishearing fixes, lowercased) to live transcripts before scoring/saving; "
                             "metrics are unchanged (the scorer harmonizes symmetrically)")
    p_eval.add_argument("--save-pred", type=Path, default=None, help="Optional path to save live eval CSV")
    p_eval.add_argument("--json-out", type=Path, default=None, help="Optional path to save JSON evaluation report")
    p_eval.add_argument("--show-errors", type=int, default=10, help="Number of worst-WER clips to print")
    p_eval.set_defaults(func=_cmd_eval)

    # train
    p_trn = subparsers.add_parser(
        "train", help="Fine-tune Whisper or Cohere Transcribe 2 LoRA on Apple Silicon MPS and export"
    )
    p_trn.add_argument("--dataset-dir", type=Path, default=None, help="Packaged Hugging Face AudioFolder directory")
    p_trn.add_argument("--train-csv", type=Path, action="append", help="Audited CSV(s) for training (repeatable)")
    p_trn.add_argument("--eval-csv", type=Path, action="append", help="Optional audited CSV(s) for held-out eval")
    p_trn.add_argument("--staging-dir", type=Path, default=None, help="Staging root containing wavs/ (auto-inferred)")
    p_trn.add_argument("--base-model", type=str, default="openai/whisper-small.en",
                        help="Base checkpoint; family auto-detected (whisper* or cohere_asr_v2)")
    p_trn.add_argument("--out-dir", type=Path, required=True, help="Output directory for adapter, merged HF, and exports")
    p_trn.add_argument("--epochs", type=float, default=3.0)
    p_trn.add_argument("--max-steps", type=int, default=-1, help="Override epoch count with fixed step cap (for smoke tests)")
    p_trn.add_argument("--batch-size", type=int, default=8)
    p_trn.add_argument("--grad-accum", type=int, default=2)
    p_trn.add_argument("--lr", type=float, default=1e-4)
    p_trn.add_argument("--warmup-ratio", type=float, default=0.1)
    p_trn.add_argument("--lora-r", type=int, default=64)
    p_trn.add_argument("--lora-alpha", type=int, default=128)
    p_trn.add_argument("--lora-dropout", type=float, default=0.05)
    p_trn.add_argument("--lora-targets", type=str, default=None,
                        help="Comma-separated LoRA target module suffixes (default: family attention projections)")
    p_trn.add_argument("--seed", type=int, default=42)
    p_trn.add_argument("--language", type=str, default="en", help="Cohere prompt language code")
    p_trn.add_argument("--transcript-mode", type=str, default="clean", choices=["verbatim", "clean"],
                        help="Cohere prompt transcript mode")
    p_trn.add_argument("--max-clip-sec", type=float, default=35.0,
                        help="Drop clips longer than this for Cohere bases (processor chunking); 0 disables")
    p_trn.add_argument("--no-export-ggml", action="store_true", help="Skip GGML/quantized export after merging (Whisper)")
    p_trn.add_argument("--quantize", type=str, default="q5_1", help="GGML quantization type (e.g., q5_1, q8_0, none)")
    p_trn.add_argument("--export-ct2", action="store_true", help="Also export CTranslate2 int8 directory (Whisper)")
    p_trn.add_argument("--export-gguf", action="store_true", help="Export CrispASR GGUF f16 + quantized (Cohere)")
    p_trn.add_argument("--gguf-quantize", type=str, default="q8_0", help="GGUF quantization type (e.g., q8_0, q6_k, none)")
    p_trn.add_argument("--crispasr-dir", type=Path, default=Path("models/crispasr"),
                        help="Directory containing crispasr-quantize for GGUF quantization")
    p_trn.set_defaults(func=_cmd_train)

    # export
    p_exp = subparsers.add_parser("export", help="Convert merged HF Whisper directory to GGML Q5_1 / CT2")
    p_exp.add_argument("--hf-dir", type=Path, required=True, help="Merged Hugging Face Whisper model directory")
    p_exp.add_argument("--out-dir", type=Path, required=True, help="Output directory for exported models")
    p_exp.add_argument("--quantize", type=str, default="q5_1", help="GGML quantization type (e.g., q5_1, none)")
    p_exp.add_argument("--f32", action="store_true", help="Write f32 base GGML instead of f16 before quantizing")
    p_exp.add_argument("--export-ct2", action="store_true", help="Also export CTranslate2 int8 directory")
    p_exp.set_defaults(func=_cmd_export)

    # benchmark
    p_bmk = subparsers.add_parser("benchmark", help="Freeze an audited CSV into a standalone benchmarks/ gold set")
    p_bmk.add_argument("--input", type=Path, required=True, help="Audited CSV path (*_audited.csv)")
    p_bmk.add_argument("--out-dir", type=Path, required=True, help="Target benchmark directory (e.g., benchmarks/cockpit_e16)")
    p_bmk.add_argument("--staging-dir", type=Path, default=None, help="Staging root containing wavs/ (auto-inferred)")
    p_bmk.add_argument("--baseline", type=Path, action="append", help="Optional baseline prediction CSV(s) to copy")
    p_bmk.set_defaults(func=_cmd_benchmark)

    return parser


def main() -> None:
    parser = build_parser()
    args = parser.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
