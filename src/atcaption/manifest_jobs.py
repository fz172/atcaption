"""Manifest-driven batch transcription, shared by both CLIs.

The job logic (manifest filtering, even sampling, resume, draft-CSV writing)
lives here once so the two entry points stay thin and never duplicate it:

- the production ``atcaption`` CLI runs it with the CrispASR backend;
- the dev-only ``atcaption-train`` CLI runs it with the teacher backends for
  draft generation.

The caller supplies ``make_transcriber`` — a zero-arg callable returning an
already-constructed :class:`~atcaption.transcribers.base.Transcriber`. This
package never reaches into ``training/``; the training CLI passes its own
factory in (the allowed dependency direction: training -> shared).
"""

from __future__ import annotations

import csv
from collections import defaultdict
from collections.abc import Callable
from pathlib import Path

from tqdm import tqdm

from atcaption.metadata import DRAFT_FIELDNAMES, get_prompt_for_airport
from atcaption.normalize import normalize_transcript, post_normalize_transcript
from atcaption.transcribers.base import Transcriber


def select_evenly_across_sources(rows: list[dict[str, str]], limit: int) -> list[dict[str, str]]:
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


def run_manifest_transcription(
    manifest: Path,
    backend: str,
    model: str,
    *,
    make_transcriber: Callable[[], Transcriber],
    out: Path | None = None,
    airport: list[str] | None = None,
    facility: list[str] | None = None,
    start_sec: float | None = None,
    end_sec: float | None = None,
    clip_id: list[str] | None = None,
    limit: int | None = None,
    sample_evenly: bool = False,
    resume: bool = False,
    prompt: str | None = None,
    post_normalize: bool = False,
) -> Path:
    """Run a transcription backend over manifest rows and write a draft CSV.

    Returns the output CSV path. Flushes per clip so interrupted runs can
    resume with ``resume=True``.
    """
    if not manifest.exists():
        raise FileNotFoundError(f"Manifest not found: {manifest}")

    with open(manifest, newline="", encoding="utf-8") as f:
        rows = list(csv.DictReader(f))

    if airport:
        target_airports = {a.upper() for a in airport}
        rows = [r for r in rows if r["airport"].upper() in target_airports]
    if facility:
        target_facilities = {fac.lower() for fac in facility}
        rows = [r for r in rows if r["facility"].lower() in target_facilities]
    if start_sec is not None:
        start_ms = int(round(start_sec * 1000.0))
        rows = [r for r in rows if int(r["end_ms"]) >= start_ms]
    if end_sec is not None:
        end_ms = int(round(end_sec * 1000.0))
        rows = [r for r in rows if int(r["start_ms"]) <= end_ms]
    if clip_id:
        target_ids = set(clip_id)
        rows = [r for r in rows if r["clip_id"] in target_ids]

    if not rows:
        raise ValueError("No manifest rows match the specified --airport / --facility filters.")

    if limit is not None:
        if sample_evenly:
            rows = select_evenly_across_sources(rows, limit)
        else:
            rows = rows[:limit]

    staging_root = manifest.parent
    out_csv = out or (staging_root / "drafts" / f"{backend}_{model.replace('/', '__')}.csv")
    out_csv.parent.mkdir(parents=True, exist_ok=True)

    done_ids: set[str] = set()
    existing_rows: list[dict[str, str]] = []
    if resume and out_csv.exists():
        with open(out_csv, newline="", encoding="utf-8") as f:
            existing_rows = list(csv.DictReader(f))
        done_ids = {r["clip_id"] for r in existing_rows}
        rows = [r for r in rows if r["clip_id"] not in done_ids]
        print(f"Resuming: {len(done_ids)} clips already completed, {len(rows)} remaining.")

    if not rows:
        print(f"All selected clips are already present in {out_csv}")
        return out_csv

    transcriber = make_transcriber()

    write_mode = "a" if (resume and out_csv.exists() and existing_rows) else "w"
    with open(out_csv, write_mode, newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=DRAFT_FIELDNAMES)
        if write_mode == "w":
            writer.writeheader()

        latencies: list[float] = []
        non_empty = 0
        for row in tqdm(rows, desc=f"Transcribing ({backend})"):
            wav_path = Path(row["wav_path"])
            if not wav_path.is_absolute():
                wav_path = staging_root / wav_path

            row_prompt = get_prompt_for_airport(row["airport"], custom_prompt=prompt)
            result = transcriber.transcribe(wav_path, prompt=row_prompt)
            norm = post_normalize_transcript(result.text) if post_normalize else normalize_transcript(result.text)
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
    return out_csv
