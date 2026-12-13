"""Stage 6: Leakage-free Hugging Face AudioFolder packaging and QA verification."""

from __future__ import annotations

import csv
import re
import shutil
from collections import defaultdict
from pathlib import Path

import soundfile as sf

from atcaption.normalize import normalize_transcript

_TIMESTAMP_RE = re.compile(r"<\|[^|>]+\|>")
_BRACKET_RE = re.compile(r"\[[^\]]*\]")


def _resolve_transcript_column(row: dict[str, str]) -> str:
    for col in ("final_transcription", "normalized_transcription", "transcription", "draft_transcription"):
        val = (row.get(col) or "").strip()
        if val:
            return val
    return ""


def package_dataset(
    input_csv: Path,
    staging_dir: Path,
    out_dir: Path,
    test_ratio: float = 0.15,
) -> dict[str, int | float]:
    """Assemble train/test AudioFolder dataset with session-level split isolation and run QA."""
    if not input_csv.exists():
        raise FileNotFoundError(f"Input CSV not found: {input_csv}")

    with open(input_csv, newline="", encoding="utf-8") as f:
        rows = list(csv.DictReader(f))

    # Filter rejected or empty rows
    valid_rows: list[dict[str, str]] = []
    for row in rows:
        status = (row.get("audit_status") or "").strip().lower()
        if status == "reject":
            continue
        text = normalize_transcript(_resolve_transcript_column(row))
        if len(text) < 2:
            continue
        row = dict(row)
        row["_clean_text"] = text
        valid_rows.append(row)

    if not valid_rows:
        raise ValueError(f"No valid transcribed rows found in {input_csv}")

    # Group by recording day when known (so multiple archives from the same
    # controller/date never split across train/test), else by source_file.
    sessions: dict[tuple[str, str], list[dict[str, str]]] = defaultdict(list)
    for row in valid_rows:
        rec_date = (row.get("recording_date") or "UNKNOWN").strip() or "UNKNOWN"
        src_file = (row.get("source_file") or "UNKNOWN").strip() or "UNKNOWN"
        session_key = ("date", rec_date) if rec_date != "UNKNOWN" else ("source", src_file)
        sessions[session_key].append(row)

    sorted_sessions = sorted(sessions.items(), key=lambda kv: len(kv[1]), reverse=True)
    target_test_count = max(1, int(round(len(valid_rows) * test_ratio)))

    train_rows: list[dict[str, str]] = []
    test_rows: list[dict[str, str]] = []

    if len(sorted_sessions) == 1:
        # Single session fallback: preserve chronological tail split
        items = sorted_sessions[0][1]
        cut = max(1, len(items) - target_test_count)
        train_rows = items[:cut]
        test_rows = items[cut:]
    else:
        # Assign smallest/separate sessions greedily until reaching ~test_ratio
        test_count = 0
        for _, items in reversed(sorted_sessions):
            if test_count < target_test_count and len(train_rows) + len(test_rows) + len(items) < len(valid_rows):
                test_rows.extend(items)
                test_count += len(items)
            else:
                train_rows.extend(items)

    if out_dir.exists():
        shutil.rmtree(out_dir)
    (out_dir / "train").mkdir(parents=True, exist_ok=True)
    (out_dir / "test").mkdir(parents=True, exist_ok=True)

    metadata_entries: list[dict[str, str]] = []
    train_sources: set[str] = set()
    test_sources: set[str] = set()
    train_dates: set[str] = set()
    test_dates: set[str] = set()

    for split_name, split_rows in (("train", train_rows), ("test", test_rows)):
        for idx, row in enumerate(split_rows):
            src_wav = Path(row["wav_path"])
            if not src_wav.is_absolute():
                src_wav = staging_dir / src_wav
            if not src_wav.exists():
                raise FileNotFoundError(f"Referenced WAV missing: {src_wav}")

            dest_name = f"{split_name}/{row.get('clip_id') or f'atc_{idx:05d}'}.wav"
            dest_wav = out_dir / dest_name
            shutil.copy2(src_wav, dest_wav)

            metadata_entries.append({"file_name": dest_name, "transcription": row["_clean_text"]})
            src_key = row.get("source_file", "UNKNOWN")
            rec_date = (row.get("recording_date") or "UNKNOWN").strip() or "UNKNOWN"
            if split_name == "train":
                train_sources.add(src_key)
                if rec_date != "UNKNOWN":
                    train_dates.add(rec_date)
            else:
                test_sources.add(src_key)
                if rec_date != "UNKNOWN":
                    test_dates.add(rec_date)

    metadata_csv = out_dir / "metadata.csv"
    with open(metadata_csv, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=["file_name", "transcription"], quoting=csv.QUOTE_MINIMAL)
        writer.writeheader()
        writer.writerows(metadata_entries)

    qa_report = validate_audiofolder(out_dir)
    if len(sorted_sessions) > 1:
        overlap_src = train_sources & test_sources
        overlap_dates = train_dates & test_dates
        if overlap_src or overlap_dates:
            raise AssertionError(
                f"Session leakage detected across train/test: sources={overlap_src}, dates={overlap_dates}"
            )

    return {
        "train_clips": len(train_rows),
        "test_clips": len(test_rows),
        "total_clips": len(metadata_entries),
        "total_duration_sec": qa_report["total_duration_sec"],
    }


def validate_audiofolder(dataset_dir: Path) -> dict[str, float | int]:
    """Run integrity checks on a packaged Hugging Face AudioFolder dataset."""
    metadata_csv = dataset_dir / "metadata.csv"
    if not metadata_csv.exists():
        raise FileNotFoundError(f"Missing metadata.csv in {dataset_dir}")

    with open(metadata_csv, newline="", encoding="utf-8") as f:
        rows = list(csv.DictReader(f))

    if not rows:
        raise ValueError("metadata.csv is empty")

    csv_files: set[str] = set()
    total_duration = 0.0
    for row in rows:
        rel_path = row["file_name"]
        text = row["transcription"]
        if not text.strip():
            raise ValueError(f"Empty transcription for {rel_path}")
        if _TIMESTAMP_RE.search(text) or _BRACKET_RE.search(text):
            raise ValueError(f"Unnormalized timestamp/bracket tag in {rel_path}: {text}")

        wav_path = dataset_dir / rel_path
        if not wav_path.exists():
            raise FileNotFoundError(f"Missing audio file listed in metadata.csv: {wav_path}")

        info = sf.info(wav_path)
        if info.samplerate != 16000 or info.channels != 1 or info.subtype != "PCM_16":
            raise ValueError(
                f"Invalid WAV format for {rel_path}: sr={info.samplerate}, "
                f"ch={info.channels}, subtype={info.subtype}"
            )
        if info.duration < 1.0 or info.duration > 15.0:
            raise ValueError(f"Clip duration out of [1.0, 15.0]s bounds for {rel_path}: {info.duration:.2f}s")

        csv_files.add(rel_path)
        total_duration += info.duration

    disk_files = {
        str(p.relative_to(dataset_dir))
        for p in dataset_dir.rglob("*.wav")
        if p.is_file()
    }
    if csv_files != disk_files:
        missing_in_csv = disk_files - csv_files
        missing_on_disk = csv_files - disk_files
        raise AssertionError(
            f"Audio/CSV parity mismatch (extra on disk: {len(missing_in_csv)}, missing on disk: {len(missing_on_disk)})"
        )

    return {"clips": len(rows), "total_duration_sec": round(total_duration, 2)}
