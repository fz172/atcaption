"""Audio decoding and Silero VAD speech segmentation for LiveATC archives."""

from __future__ import annotations

import csv
import os
import re
import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path

import numpy as np
import soundfile as sf
import torch
from silero_vad import get_speech_timestamps, load_silero_vad

from atcaption.metadata import parse_liveatc_filename

AUDIO_EXTENSIONS = {".mp3", ".wav", ".m4a", ".flac", ".webm", ".opus", ".ogg", ".mp4"}

MANIFEST_FIELDNAMES = [
    "clip_id",
    "wav_path",
    "source_file",
    "airport",
    "mount",
    "facility",
    "recording_date",
    "utc_time",
    "start_ms",
    "end_ms",
    "duration_sec",
]


@dataclass(frozen=True)
class SegmenterConfig:
    """Tuned Silero VAD and audio conditioning settings for VHF radio."""

    sample_rate: int = 16000
    vad_threshold: float = 0.45
    min_speech_ms: int = 600
    min_silence_ms: int = 350
    speech_pad_ms: int = 180
    min_clip_sec: float = 1.0
    max_clip_sec: float = 15.0
    target_peak: float = 0.89  # -1 dBFS


def decode_audio_ffmpeg(path: Path, sample_rate: int = 16000) -> np.ndarray:
    """Decode an audio file to a mono float32 waveform at target sample_rate via ffmpeg."""
    cmd = [
        "ffmpeg",
        "-v",
        "error",
        "-i",
        str(path),
        "-f",
        "f32le",
        "-acodec",
        "pcm_f32le",
        "-ac",
        "1",
        "-ar",
        str(sample_rate),
        "pipe:1",
    ]
    proc = subprocess.run(cmd, capture_output=True, check=False)
    if proc.returncode != 0:
        stderr = proc.stderr.decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"ffmpeg failed decoding {path}: {stderr}")
    audio = np.frombuffer(proc.stdout, dtype=np.float32).copy()
    if audio.size == 0:
        raise RuntimeError(f"ffmpeg decoded 0 audio samples from {path}")
    return audio


def _unique_dest_path(dest_dir: Path, filename: str) -> Path:
    candidate = dest_dir / filename
    if not candidate.exists():
        return candidate
    stem = Path(filename).stem
    suffix = Path(filename).suffix
    idx = 1
    while True:
        alt = dest_dir / f"{stem}_{idx}{suffix}"
        if not alt.exists():
            return alt
        idx += 1


def segment_audio_files(
    audio_files: list[Path],
    out_dir: Path,
    config: SegmenterConfig | None = None,
    processed_dir: Path | None = Path("training/processed"),
    append_manifest: bool = True,
) -> list[dict[str, str | int | float]]:
    """Decode audio files, slice speech segments with Silero VAD, and write staging manifest."""
    cfg = config or SegmenterConfig()
    if not audio_files:
        raise FileNotFoundError("No audio files provided to segment_audio_files")

    wavs_dir = out_dir / "wavs"
    wavs_dir.mkdir(parents=True, exist_ok=True)

    print("Loading Silero VAD (ONNX)...")
    vad_model = load_silero_vad(onnx=True)

    manifest_rows: list[dict[str, str | int | float]] = []
    file_summaries: list[tuple[str, float, float, int]] = []

    for audio_path in audio_files:
        meta = parse_liveatc_filename(audio_path)
        audio_np = decode_audio_ffmpeg(audio_path, sample_rate=cfg.sample_rate)
        raw_duration_sec = audio_np.size / cfg.sample_rate

        wav_tensor = torch.from_numpy(audio_np)
        speech_segments = get_speech_timestamps(
            wav_tensor,
            vad_model,
            sampling_rate=cfg.sample_rate,
            threshold=cfg.vad_threshold,
            min_speech_duration_ms=cfg.min_speech_ms,
            min_silence_duration_ms=cfg.min_silence_ms,
            speech_pad_ms=cfg.speech_pad_ms,
            return_seconds=False,
        )

        if meta.mount == "UNKNOWN":
            prefix = re.sub(r"[^A-Za-z0-9_-]+", "_", audio_path.stem).strip("_") or "clip"
        else:
            date_compact = meta.recording_date.replace("-", "")
            prefix = f"{meta.mount}_{meta.facility}_{date_compact}_{meta.utc_time}"

        kept_count = 0
        kept_speech_sec = 0.0
        for seg in speech_segments:
            start_sample = int(seg["start"])
            end_sample = int(seg["end"])
            duration_sec = (end_sample - start_sample) / cfg.sample_rate
            if duration_sec < cfg.min_clip_sec or duration_sec > cfg.max_clip_sec:
                continue

            clip_audio = audio_np[start_sample:end_sample]
            peak = float(np.max(np.abs(clip_audio)))
            if peak <= 1e-4:
                continue
            clip_audio = (clip_audio / peak) * cfg.target_peak

            clip_id = f"{prefix}_{kept_count:04d}"
            wav_rel_path = Path("wavs") / f"{clip_id}.wav"
            wav_abs_path = out_dir / wav_rel_path
            sf.write(wav_abs_path, clip_audio, cfg.sample_rate, subtype="PCM_16")

            manifest_rows.append(
                {
                    "clip_id": clip_id,
                    "wav_path": str(wav_rel_path),
                    "source_file": meta.source_file,
                    "airport": meta.airport,
                    "mount": meta.mount,
                    "facility": meta.facility,
                    "recording_date": meta.recording_date,
                    "utc_time": meta.utc_time,
                    "start_ms": int(round(start_sample * 1000.0 / cfg.sample_rate)),
                    "end_ms": int(round(end_sample * 1000.0 / cfg.sample_rate)),
                    "duration_sec": round(duration_sec, 2),
                }
            )
            kept_count += 1
            kept_speech_sec += duration_sec

        file_summaries.append((meta.source_file, raw_duration_sec, kept_speech_sec, kept_count))

    manifest_path = out_dir / "segments_manifest.csv"
    combined_rows: list[dict[str, str | int | float]] = []
    if append_manifest and manifest_path.exists():
        with open(manifest_path, newline="", encoding="utf-8") as f:
            existing_rows = list(csv.DictReader(f))
        seen_ids = {r["clip_id"] for r in existing_rows}
        combined_rows.extend(existing_rows)
        for row in manifest_rows:
            if row["clip_id"] not in seen_ids:
                combined_rows.append(row)
                seen_ids.add(str(row["clip_id"]))
    else:
        combined_rows = manifest_rows

    fd, tmp_name = tempfile.mkstemp(prefix=".manifest_", suffix=".csv", dir=str(out_dir))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", newline="", encoding="utf-8") as f:
            writer = csv.DictWriter(f, fieldnames=MANIFEST_FIELDNAMES, extrasaction="ignore")
            writer.writeheader()
            writer.writerows(combined_rows)
        os.replace(tmp_path, manifest_path)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise

    print("\nSegmentation Summary:")
    print(f"{'Source File':<36} {'Raw (min)':>10} {'Speech (min)':>13} {'Density':>9} {'Clips':>7}")
    print("-" * 80)
    total_raw = 0.0
    total_speech = 0.0
    for src, raw_s, speech_s, count in file_summaries:
        density = (speech_s / raw_s * 100.0) if raw_s > 0 else 0.0
        print(f"{src:<36} {raw_s / 60.0:>10.1f} {speech_s / 60.0:>13.2f} {density:>8.1f}% {count:>7d}")
        total_raw += raw_s
        total_speech += speech_s
    total_density = (total_speech / total_raw * 100.0) if total_raw > 0 else 0.0
    print("-" * 80)
    print(
        f"{'TOTAL':<36} {total_raw / 60.0:>10.1f} {total_speech / 60.0:>13.2f} "
        f"{total_density:>8.1f}% {len(manifest_rows):>7d}"
    )
    print(f"\nManifest written to: {manifest_path} ({len(combined_rows)} total rows)")

    if processed_dir is not None:
        processed_dir.mkdir(parents=True, exist_ok=True)
        moved: list[str] = []
        for audio_path in audio_files:
            if audio_path.parent.resolve() == processed_dir.resolve():
                continue
            dest = _unique_dest_path(processed_dir, audio_path.name)
            shutil.move(str(audio_path), str(dest))
            moved.append(f"{audio_path.name} -> {dest}")
        if moved:
            print(f"Moved {len(moved)} processed file(s) to {processed_dir}/:")
            for item in moved:
                print(f"  - {item}")

    return manifest_rows


def segment_raw_directory(
    raw_dir: Path,
    out_dir: Path,
    config: SegmenterConfig | None = None,
    airports: set[str] | None = None,
    processed_dir: Path | None = Path("training/processed"),
    append_manifest: bool = True,
) -> list[dict[str, str | int | float]]:
    """Scan raw_dir for audio files and segment them via Silero VAD."""
    if not raw_dir.exists():
        raise FileNotFoundError(f"Raw audio directory not found: {raw_dir}")

    audio_files = sorted(
        p
        for p in raw_dir.rglob("*")
        if p.is_file()
        and p.suffix.lower() in AUDIO_EXTENSIONS
        and not any(part.startswith(".") for part in p.parts)
    )
    if airports:
        normalized_airports = {a.upper() for a in airports}
        audio_files = [p for p in audio_files if parse_liveatc_filename(p).airport in normalized_airports]

    if not audio_files:
        raise FileNotFoundError(f"No matching audio files found under {raw_dir}")

    return segment_audio_files(
        audio_files=audio_files,
        out_dir=out_dir,
        config=config,
        processed_dir=processed_dir,
        append_manifest=append_manifest,
    )
