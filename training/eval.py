"""Evaluation metrics and runner for ATC transcription benchmarks."""

from __future__ import annotations

import csv
import json
import shutil
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from tqdm import tqdm

from training.audit import resolve_staging_dir
from atcaption.metadata import DRAFT_FIELDNAMES, get_prompt_for_airport
from atcaption.normalize import normalize_transcript, post_normalize_transcript
from training.transcribers import create_teacher_transcriber as create_transcriber

# WER scoring path — single source of truth lives in the shared ``atcaption``
# package (``src/atcaption/wer.py``, pure stdlib) so the Pi daemon's P2.3
# regression suite scores with exactly the same methodology (§12.4/B10: the
# daemon reaches it via atcaption_daemon.shared without the heavy root deps).
# Re-exported here under the historical names for training-side callers.
from atcaption.wer import (  # noqa: F401 — re-export surface
    _CALLSIGN_DIGIT_STOP_WORDS as _CALLSIGN_DIGIT_STOP_WORDS,
    _DIGIT_COMMA_RE as _DIGIT_COMMA_RE,
    _DIGIT_HYPHEN_RE as _DIGIT_HYPHEN_RE,
    _DIGIT_LETTER_JOIN_RE as _DIGIT_LETTER_JOIN_RE,
    _NATO_PHONETICS as _NATO_PHONETICS,
    _NUMBER_TOKEN_RE as _NUMBER_TOKEN_RE,
    _SPOKEN_DIGITS as _SPOKEN_DIGITS,
    _WORD_ALIASES as _WORD_ALIASES,
    atc_normalization,
    eval_normalize_words,
    extract_callsigns,
    extract_numbers,
    set_atc_normalization,
)
from atcaption.wer import collapse_spoken_digits as _collapse_spoken_digits
from atcaption.wer import levenshtein as _levenshtein


@dataclass(frozen=True)
class ClipEvalResult:
    clip_id: str
    duration_sec: float
    ref_text: str
    hyp_text: str
    word_errors: int
    ref_words: int
    wer: float
    ref_numbers: list[str]
    hyp_numbers: list[str]
    number_errors: int
    ref_callsigns: list[str]
    matched_callsigns: list[str]
    missed_callsigns: list[str]
    latency_sec: float | None


@dataclass(frozen=True)
class EvalReport:
    gold_csv: str
    pred_source: str
    clips_evaluated: int
    total_duration_sec: float
    wer: float
    total_word_errors: int
    total_ref_words: int
    exact_clips: int
    number_error_rate: float
    total_number_errors: int
    total_ref_numbers: int
    digit_exact_clips: int
    clips_with_numbers: int
    callsign_accuracy: float | None
    matched_callsigns: int
    total_callsigns: int
    avg_latency_sec: float | None
    clip_results: list[ClipEvalResult]


def _load_gold_rows(gold_csv: Path) -> list[dict[str, str]]:
    if not gold_csv.exists():
        raise FileNotFoundError(f"Gold CSV not found: {gold_csv}")
    with open(gold_csv, newline="", encoding="utf-8") as f:
        rows = list(csv.DictReader(f))
    audited = [
        r
        for r in rows
        if (r.get("audit_status") or "").strip().lower() in {"approved", "edited"}
        and (r.get("final_transcription") or "").strip()
    ]
    if not audited:
        raise ValueError(
            f"No approved/edited rows with final_transcription found in {gold_csv}"
        )
    return audited


def _resolve_pred_text(row: dict[str, str], pred_col: str | None = None) -> str:
    if pred_col:
        return (row.get(pred_col) or "").strip()
    for col in ("normalized_transcription", "draft_transcription", "transcription", "final_transcription"):
        val = (row.get(col) or "").strip()
        if val:
            return val
    return ""


def _score_pairs(
    gold_rows: list[dict[str, str]],
    hyp_by_id: dict[str, tuple[str, float | None]],
    gold_csv: Path,
    pred_source: str,
) -> EvalReport:
    results: list[ClipEvalResult] = []
    tot_word_err = 0
    tot_ref_words = 0
    exact_clips = 0

    tot_num_err = 0
    tot_ref_nums = 0
    clips_with_nums = 0
    digit_exact_clips = 0

    tot_callsigns = 0
    tot_matched_callsigns = 0
    tot_dur = 0.0
    latencies: list[float] = []

    for row in gold_rows:
        cid = row["clip_id"]
        ref_text = row["final_transcription"].strip()
        hyp_text, lat = hyp_by_id.get(cid, ("", None))
        if lat is not None:
            latencies.append(lat)
        try:
            dur = float(row.get("duration_sec") or 0.0)
        except ValueError:
            dur = 0.0
        tot_dur += dur

        ref_words = eval_normalize_words(ref_text)
        hyp_words = eval_normalize_words(hyp_text)
        w_err = _levenshtein(ref_words, hyp_words)
        clip_wer = w_err / len(ref_words) if ref_words else 0.0
        tot_word_err += w_err
        tot_ref_words += len(ref_words)
        if w_err == 0:
            exact_clips += 1

        ref_nums = extract_numbers(ref_text)
        hyp_nums = extract_numbers(hyp_text)
        n_err = _levenshtein(ref_nums, hyp_nums)
        tot_num_err += n_err
        tot_ref_nums += len(ref_nums)
        if ref_nums:
            clips_with_nums += 1
            if n_err == 0:
                digit_exact_clips += 1

        ref_cs = extract_callsigns(ref_text)
        hyp_joined = " ".join(_collapse_spoken_digits(hyp_words))
        matched_cs = [cs for cs in ref_cs if cs in hyp_joined]
        missed_cs = [cs for cs in ref_cs if cs not in hyp_joined]
        tot_callsigns += len(ref_cs)
        tot_matched_callsigns += len(matched_cs)

        results.append(
            ClipEvalResult(
                clip_id=cid,
                duration_sec=dur,
                ref_text=ref_text,
                hyp_text=hyp_text,
                word_errors=w_err,
                ref_words=len(ref_words),
                wer=round(clip_wer, 4),
                ref_numbers=ref_nums,
                hyp_numbers=hyp_nums,
                number_errors=n_err,
                ref_callsigns=ref_cs,
                matched_callsigns=matched_cs,
                missed_callsigns=missed_cs,
                latency_sec=lat,
            )
        )

    return EvalReport(
        gold_csv=str(gold_csv),
        pred_source=pred_source,
        clips_evaluated=len(results),
        total_duration_sec=round(tot_dur, 2),
        wer=round(tot_word_err / tot_ref_words, 4) if tot_ref_words else 0.0,
        total_word_errors=tot_word_err,
        total_ref_words=tot_ref_words,
        exact_clips=exact_clips,
        number_error_rate=round(tot_num_err / tot_ref_nums, 4) if tot_ref_nums else 0.0,
        total_number_errors=tot_num_err,
        total_ref_numbers=tot_ref_nums,
        digit_exact_clips=digit_exact_clips,
        clips_with_numbers=clips_with_nums,
        callsign_accuracy=round(tot_matched_callsigns / tot_callsigns, 4) if tot_callsigns else None,
        matched_callsigns=tot_matched_callsigns,
        total_callsigns=tot_callsigns,
        avg_latency_sec=round(sum(latencies) / len(latencies), 3) if latencies else None,
        clip_results=results,
    )


def evaluate_predictions(
    gold_csv: Path,
    pred_csv: Path | None = None,
    pred_col: str | None = None,
) -> EvalReport:
    """Score an existing prediction CSV (or gold_csv's own draft column) against final_transcription."""
    gold_rows = _load_gold_rows(gold_csv)
    target_csv = pred_csv or gold_csv
    if not target_csv.exists():
        raise FileNotFoundError(f"Prediction CSV not found: {target_csv}")

    with open(target_csv, newline="", encoding="utf-8") as f:
        pred_rows = list(csv.DictReader(f))

    hyp_by_id: dict[str, tuple[str, float | None]] = {}
    for row in pred_rows:
        cid = row.get("clip_id", "")
        if not cid:
            continue
        lat_raw = (row.get("latency_sec") or "").strip()
        try:
            lat = float(lat_raw) if lat_raw else None
        except ValueError:
            lat = None
        hyp_by_id[cid] = (_resolve_pred_text(row, pred_col=pred_col), lat)

    pred_source = f"{target_csv}"
    if pred_rows:
        b = pred_rows[0].get("backend", "")
        m = pred_rows[0].get("model_id", "")
        if b or m:
            pred_source = f"{b}:{m} ({target_csv})"

    return _score_pairs(gold_rows, hyp_by_id, gold_csv=gold_csv, pred_source=pred_source)


def evaluate_backend(
    gold_csv: Path,
    backend: str,
    model: str,
    staging_dir: Path | None = None,
    airport: str | None = None,
    prompt: str | None = None,
    models_dir: Path = Path("models"),
    device: str = "cpu",
    compute_type: str = "int8",
    beam_size: int = 5,
    save_pred: Path | None = None,
    transcript_mode: str = "verbatim",
    hotwords: str | None = None,
    hotwords_file: Path | None = None,
    hotwords_files: Sequence[Path] | None = None,
    post_normalize: bool = False,
) -> EvalReport:
    """Run a transcription backend live over audited gold clips and score the output.

    ``post_normalize`` applies the production output post-processor
    (``post_normalize_transcript``) to each transcript before it is scored and
    saved. The scorer already harmonizes reference and hypothesis with
    ``normalize_atc`` symmetrically, so this does not change metrics -- it only
    affects the saved pred CSV (production-ready text).
    """
    gold_rows = _load_gold_rows(gold_csv)
    resolved_staging = resolve_staging_dir(
        input_csv=gold_csv,
        explicit_dir=staging_dir,
        sample_wav_path=gold_rows[0].get("wav_path"),
    )

    transcriber = create_transcriber(
        backend=backend,
        model=model,
        models_dir=models_dir,
        device=device,
        compute_type=compute_type,
        beam_size=beam_size,
        transcript_mode=transcript_mode,
        hotwords=hotwords,
        hotwords_file=hotwords_file,
        hotwords_files=hotwords_files,
    )

    hyp_by_id: dict[str, tuple[str, float | None]] = {}
    saved_rows: list[dict[str, Any]] = []

    for row in tqdm(gold_rows, desc=f"Evaluating ({backend}:{model})"):
        wav_rel = Path(row["wav_path"])
        wav_path = wav_rel if wav_rel.is_absolute() else (resolved_staging / wav_rel)
        if not wav_path.exists():
            raise FileNotFoundError(f"Audio clip missing for {row['clip_id']}: {wav_path}")

        row_airport = airport or row.get("airport") or "DEFAULT"
        effective_prompt = get_prompt_for_airport(row_airport, custom_prompt=prompt)
        res = transcriber.transcribe(wav_path, prompt=effective_prompt)
        norm = post_normalize_transcript(res.text) if post_normalize else normalize_transcript(res.text)
        hyp_by_id[row["clip_id"]] = (norm, res.latency_sec)

        if save_pred is not None:
            saved_rows.append(
                {
                    "clip_id": row["clip_id"],
                    "wav_path": row["wav_path"],
                    "source_file": row.get("source_file", ""),
                    "airport": row_airport,
                    "facility": row.get("facility", ""),
                    "recording_date": row.get("recording_date", ""),
                    "utc_time": row.get("utc_time", ""),
                    "start_ms": row.get("start_ms", ""),
                    "end_ms": row.get("end_ms", ""),
                    "duration_sec": row.get("duration_sec", ""),
                    "backend": res.backend,
                    "model_id": res.model_id,
                    "draft_transcription": res.text,
                    "normalized_transcription": norm,
                    "avg_logprob": "" if res.avg_logprob is None else res.avg_logprob,
                    "no_speech_prob": "" if res.no_speech_prob is None else res.no_speech_prob,
                    "compression_ratio": "" if res.compression_ratio is None else res.compression_ratio,
                    "latency_sec": res.latency_sec,
                    "audit_status": "eval",
                }
            )

    if save_pred is not None:
        save_pred.parent.mkdir(parents=True, exist_ok=True)
        with open(save_pred, "w", newline="", encoding="utf-8") as f:
            writer = csv.DictWriter(f, fieldnames=DRAFT_FIELDNAMES)
            writer.writeheader()
            writer.writerows(saved_rows)

    return _score_pairs(
        gold_rows,
        hyp_by_id,
        gold_csv=gold_csv,
        pred_source=f"{backend}:{model} (live)",
    )


def format_eval_report(report: EvalReport, show_errors: int = 10) -> str:
    """Format an EvalReport as a readable terminal summary."""
    lines = [
        "=" * 78,
        f"Gold Set:   {report.gold_csv} ({report.clips_evaluated} clips, {report.total_duration_sec / 60.0:.2f} min)",
        f"Predictions:{report.pred_source}",
        "-" * 78,
        (
            f"WER:              {report.wer * 100:5.1f}% "
            f"({report.total_word_errors}/{report.total_ref_words} words) | "
            f"Exact clips: {report.exact_clips}/{report.clips_evaluated}"
        ),
        (
            f"Number Error Rate:{report.number_error_rate * 100:5.1f}% "
            f"({report.total_number_errors}/{report.total_ref_numbers} nums) | "
            f"Digit-exact clips: {report.digit_exact_clips}/{report.clips_with_numbers}"
        ),
    ]
    if report.callsign_accuracy is not None:
        lines.append(
            f"Callsign Accuracy:{report.callsign_accuracy * 100:5.1f}% "
            f"({report.matched_callsigns}/{report.total_callsigns} callsigns)"
        )
    else:
        lines.append("Callsign Accuracy:  N/A (0 callsigns detected in gold set)")

    if report.avg_latency_sec is not None:
        lines.append(f"Avg Latency:      {report.avg_latency_sec:.2f}s/clip")

    num_mismatches = [r for r in report.clip_results if r.number_errors > 0]
    if num_mismatches:
        lines.append("\nNumeric Mismatches:")
        for r in num_mismatches:
            lines.append(f"  - {r.clip_id}: ref={r.ref_numbers} | hyp={r.hyp_numbers}")

    cs_misses = [r for r in report.clip_results if r.missed_callsigns]
    if cs_misses:
        lines.append("\nMissed Callsigns:")
        for r in cs_misses:
            lines.append(f"  - {r.clip_id}: missed={r.missed_callsigns} | hyp='{r.hyp_text}'")

    if show_errors > 0:
        worst = sorted(
            (r for r in report.clip_results if r.word_errors > 0),
            key=lambda r: (r.wer, r.word_errors),
            reverse=True,
        )[:show_errors]
        if worst:
            lines.append(f"\nTop {len(worst)} Worst Clips:")
            for r in worst:
                lines.append(f"  [{r.clip_id}] WER={r.wer * 100:.1f}% ({r.word_errors}/{r.ref_words})")
                lines.append(f"    REF: {r.ref_text}")
                lines.append(f"    HYP: {r.hyp_text}")

    lines.append("=" * 78)
    return "\n".join(lines)


def write_eval_json(report: EvalReport, out_path: Path) -> None:
    """Serialize EvalReport to JSON."""
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(asdict(report), f, indent=2)


def promote_benchmark(
    input_csv: Path,
    out_dir: Path,
    staging_dir: Path | None = None,
    baselines: list[Path] | None = None,
) -> dict[str, int | str]:
    """Copy audited gold clips and optional baseline CSVs into a self-contained benchmarks/ directory."""
    gold_rows = _load_gold_rows(input_csv)
    resolved_staging = resolve_staging_dir(
        input_csv=input_csv,
        explicit_dir=staging_dir,
        sample_wav_path=gold_rows[0].get("wav_path"),
    )

    with open(input_csv, newline="", encoding="utf-8") as f:
        fieldnames = list(csv.DictReader(f).fieldnames or [])

    wavs_dir = out_dir / "wavs"
    wavs_dir.mkdir(parents=True, exist_ok=True)

    promoted_rows: list[dict[str, str]] = []
    for row in gold_rows:
        cid = row["clip_id"]
        src_rel = Path(row["wav_path"])
        src_wav = src_rel if src_rel.is_absolute() else (resolved_staging / src_rel)
        if not src_wav.exists():
            raise FileNotFoundError(f"Audio clip missing for {cid}: {src_wav}")

        dest_rel = Path("wavs") / f"{cid}.wav"
        dest_wav = out_dir / dest_rel
        shutil.copy2(src_wav, dest_wav)

        new_row = dict(row)
        new_row["wav_path"] = str(dest_rel)
        promoted_rows.append(new_row)

    gold_out = out_dir / "gold.csv"
    with open(gold_out, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(promoted_rows)

    for r in promoted_rows:
        if not (out_dir / r["wav_path"]).exists():
            raise FileNotFoundError(f"Promoted WAV missing after copy: {out_dir / r['wav_path']}")

    if baselines:
        baselines_dir = out_dir / "baselines"
        baselines_dir.mkdir(parents=True, exist_ok=True)
        for base_csv in baselines:
            if not base_csv.exists():
                raise FileNotFoundError(f"Baseline CSV not found: {base_csv}")
            shutil.copy2(base_csv, baselines_dir / base_csv.name)

    return {
        "clips": len(promoted_rows),
        "out_dir": str(out_dir),
        "gold_csv": str(gold_out),
    }
