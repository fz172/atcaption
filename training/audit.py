"""Local web-based human-in-the-loop audio and transcript audit tool."""

from __future__ import annotations

import csv
import json
import os
import tempfile
import threading
import urllib.parse
import webbrowser
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from atcaption.normalize import normalize_transcript


def _format_mmss(ms_str: str) -> str | None:
    if not ms_str:
        return None
    try:
        ms = int(float(ms_str))
    except ValueError:
        return None
    total_sec = ms / 1000.0
    minutes = int(total_sec // 60)
    seconds = total_sec % 60.0
    return f"{minutes:02d}:{seconds:05.2f}"


def resolve_staging_dir(
    input_csv: Path,
    explicit_dir: Path | None,
    sample_wav_path: str | None,
) -> Path:
    """Resolve the staging root containing relative wav_path entries."""
    if explicit_dir is not None:
        return explicit_dir

    candidates = [
        input_csv.parent,
        input_csv.parent.parent,
        input_csv.parent.parent.parent,
        Path("training/staging"),
    ]
    if sample_wav_path:
        wav_rel = Path(sample_wav_path)
        if wav_rel.is_absolute():
            return wav_rel.parent.parent
        for cand in candidates:
            if (cand / wav_rel).exists():
                return cand
    return input_csv.parent.parent if input_csv.parent.name == "drafts" else input_csv.parent


class AuditSession:
    """Thread-safe in-memory state and atomic CSV persistence for transcript auditing."""

    def __init__(
        self,
        input_csv: Path,
        out_csv: Path | None = None,
        compare_csv: Path | None = None,
        staging_dir: Path | None = None,
    ) -> None:
        if not input_csv.exists():
            raise FileNotFoundError(f"Input CSV not found: {input_csv}")

        self.input_csv = input_csv
        self.out_csv = out_csv or input_csv.with_name(f"{input_csv.stem}_audited.csv")
        self.compare_csv = compare_csv
        self._lock = threading.Lock()

        with open(input_csv, newline="", encoding="utf-8") as f:
            reader = csv.DictReader(f)
            base_fields = list(reader.fieldnames or [])
            raw_rows = list(reader)

        if not raw_rows:
            raise ValueError(f"Input CSV is empty: {input_csv}")

        self.staging_dir = resolve_staging_dir(
            input_csv=input_csv,
            explicit_dir=staging_dir,
            sample_wav_path=raw_rows[0].get("wav_path"),
        )

        # Resume saved audit decisions if out_csv already exists
        saved_by_id: dict[str, dict[str, str]] = {}
        if self.out_csv.exists():
            with open(self.out_csv, newline="", encoding="utf-8") as f:
                for row in csv.DictReader(f):
                    cid = row.get("clip_id", "")
                    if cid:
                        saved_by_id[cid] = row

        # Load optional comparison CSV for dual-model review
        compare_by_id: dict[str, dict[str, str]] = {}
        if compare_csv is not None:
            if not compare_csv.exists():
                raise FileNotFoundError(f"Compare CSV not found: {compare_csv}")
            with open(compare_csv, newline="", encoding="utf-8") as f:
                for row in csv.DictReader(f):
                    cid = row.get("clip_id", "")
                    if cid:
                        compare_by_id[cid] = row

        self.fieldnames = list(base_fields)
        for col in ("final_transcription", "audit_status"):
            if col not in self.fieldnames:
                self.fieldnames.append(col)

        self.rows: list[dict[str, str]] = []
        self._by_id: dict[str, dict[str, Any]] = {}
        self._alt_by_id: dict[str, dict[str, str]] = {}

        for idx, row in enumerate(raw_rows):
            item = dict(row)
            cid = item["clip_id"]

            saved = saved_by_id.get(cid)
            if saved is not None:
                item["audit_status"] = (saved.get("audit_status") or "pending").strip() or "pending"
                item["final_transcription"] = (saved.get("final_transcription") or "").strip()
            else:
                item["audit_status"] = (item.get("audit_status") or "pending").strip() or "pending"
                item["final_transcription"] = (item.get("final_transcription") or "").strip()

            self.rows.append(item)

            alt_row = compare_by_id.get(cid)
            alt_text = ""
            alt_label = ""
            if alt_row is not None:
                alt_text = (
                    alt_row.get("normalized_transcription")
                    or alt_row.get("draft_transcription")
                    or ""
                ).strip()
                alt_label = f"{alt_row.get('backend', '')}:{alt_row.get('model_id', '')}".strip(":")

            self._alt_by_id[cid] = {"text": alt_text, "label": alt_label}
            self._by_id[cid] = {"index": idx, "row": item}

    def _primary_draft(self, row: dict[str, str]) -> str:
        return normalize_transcript(
            row.get("normalized_transcription")
            or row.get("draft_transcription")
            or row.get("transcription")
            or ""
        )

    def _serialize_clip(self, idx: int, row: dict[str, str]) -> dict[str, Any]:
        cid = row["clip_id"]
        primary_draft = self._primary_draft(row)
        alt_info = self._alt_by_id.get(cid, {"text": "", "label": ""})
        alt_text = normalize_transcript(alt_info["text"]) if alt_info["text"] else ""
        disagrees = bool(alt_text and primary_draft.lower() != alt_text.lower())

        start_fmt = _format_mmss(row.get("start_ms", ""))
        end_fmt = _format_mmss(row.get("end_ms", ""))
        timestamp_range = f"{start_fmt} - {end_fmt}" if start_fmt and end_fmt else ""

        avg_logprob_raw = (row.get("avg_logprob") or "").strip()
        try:
            avg_logprob = float(avg_logprob_raw) if avg_logprob_raw else None
        except ValueError:
            avg_logprob = None

        try:
            duration_sec = float(row.get("duration_sec") or 0.0)
        except ValueError:
            duration_sec = 0.0

        return {
            "index": idx,
            "clip_id": cid,
            "source_file": row.get("source_file", ""),
            "airport": row.get("airport", ""),
            "facility": row.get("facility", ""),
            "recording_date": row.get("recording_date", ""),
            "utc_time": row.get("utc_time", ""),
            "timestamp_range": timestamp_range,
            "duration_sec": duration_sec,
            "backend": row.get("backend", ""),
            "model_id": row.get("model_id", ""),
            "primary_draft": primary_draft,
            "alt_draft": alt_text,
            "alt_label": alt_info["label"],
            "disagrees": disagrees,
            "final_transcription": row.get("final_transcription", ""),
            "audit_status": row.get("audit_status", "pending"),
            "avg_logprob": avg_logprob,
            "compression_ratio": row.get("compression_ratio", ""),
            "comment": row.get("comment", ""),
        }

    def _summary_locked(self) -> dict[str, Any]:
        counts = {"pending": 0, "approved": 0, "edited": 0, "reject": 0}
        approved_sec = 0.0
        for row in self.rows:
            status = row.get("audit_status", "pending")
            if status not in counts:
                status = "pending"
            counts[status] += 1
            if status in ("approved", "edited"):
                try:
                    approved_sec += float(row.get("duration_sec") or 0.0)
                except ValueError:
                    pass
        return {
            "total": len(self.rows),
            "pending": counts["pending"],
            "approved": counts["approved"],
            "edited": counts["edited"],
            "rejected": counts["reject"],
            "approved_minutes": round(approved_sec / 60.0, 2),
            "out_csv": str(self.out_csv),
            "has_compare": self.compare_csv is not None,
        }

    def get_state_payload(self) -> dict[str, Any]:
        with self._lock:
            clips = [self._serialize_clip(idx, row) for idx, row in enumerate(self.rows)]
            return {"summary": self._summary_locked(), "clips": clips}

    def get_wav_path(self, clip_id: str) -> Path:
        with self._lock:
            entry = self._by_id.get(clip_id)
            if entry is None:
                raise KeyError(f"Unknown clip_id: {clip_id}")
            rel = Path(entry["row"]["wav_path"])
        return rel if rel.is_absolute() else (self.staging_dir / rel)

    def _write_csv_atomic_locked(self) -> None:
        self.out_csv.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(prefix=".audit_", suffix=".csv", dir=str(self.out_csv.parent))
        tmp_path = Path(tmp_name)
        try:
            with os.fdopen(fd, "w", newline="", encoding="utf-8") as f:
                writer = csv.DictWriter(f, fieldnames=self.fieldnames, extrasaction="ignore")
                writer.writeheader()
                writer.writerows(self.rows)
            os.replace(tmp_path, self.out_csv)
        except Exception:
            tmp_path.unlink(missing_ok=True)
            raise

    def apply_review(self, clip_id: str, action: str, final_transcription: str) -> dict[str, Any]:
        normalized_action = action.strip().lower()
        if normalized_action not in {"approve", "reject", "pending"}:
            raise ValueError(f"Unsupported review action: {action}")

        with self._lock:
            entry = self._by_id.get(clip_id)
            if entry is None:
                raise KeyError(f"Unknown clip_id: {clip_id}")
            row = entry["row"]
            idx = entry["index"]
            cleaned = normalize_transcript(final_transcription)

            if normalized_action == "approve":
                if not cleaned:
                    raise ValueError("Cannot approve an empty transcription.")
                primary = self._primary_draft(row)
                row["final_transcription"] = cleaned
                row["audit_status"] = "approved" if cleaned == primary else "edited"
            elif normalized_action == "reject":
                row["final_transcription"] = ""
                row["audit_status"] = "reject"
            else:
                row["final_transcription"] = ""
                row["audit_status"] = "pending"

            self._write_csv_atomic_locked()
            return {
                "clip": self._serialize_clip(idx, row),
                "summary": self._summary_locked(),
            }


_HTML_PAGE = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<title>ATCaption — Transcript Audit Tool</title>
<style>
  :root {
    --bg: #0f1419;
    --panel: #171f27;
    --panel-2: #1f2933;
    --border: #2c3947;
    --text: #e6edf3;
    --muted: #9aa7b4;
    --accent: #38bdf8;
    --green: #22c55e;
    --amber: #f59e0b;
    --red: #ef4444;
  }
  * { box-sizing: border-box; }
  body {
    margin: 0;
    background: var(--bg);
    color: var(--text);
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
    line-height: 1.45;
  }
  .container {
    max-width: 1120px;
    margin: 0 auto;
    padding: 18px 20px 32px;
  }
  header {
    display: flex;
    flex-wrap: wrap;
    justify-content: space-between;
    align-items: center;
    gap: 12px;
    margin-bottom: 14px;
  }
  h1 {
    margin: 0;
    font-size: 1.25rem;
    letter-spacing: 0.02em;
  }
  .out-path {
    font-size: 0.82rem;
    color: var(--muted);
    font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
  }
  .stats-bar {
    display: flex;
    flex-wrap: wrap;
    gap: 10px;
    background: var(--panel);
    border: 1px solid var(--border);
    border-radius: 10px;
    padding: 10px 14px;
    margin-bottom: 14px;
    align-items: center;
    justify-content: space-between;
  }
  .stat-group {
    display: flex;
    flex-wrap: wrap;
    gap: 14px;
    align-items: center;
    font-size: 0.9rem;
  }
  .badge {
    display: inline-flex;
    align-items: center;
    gap: 6px;
    padding: 3px 9px;
    border-radius: 999px;
    font-weight: 600;
    font-size: 0.82rem;
    background: var(--panel-2);
    border: 1px solid var(--border);
  }
  .badge.pending { color: var(--amber); }
  .badge.approved { color: var(--green); }
  .badge.edited { color: var(--accent); }
  .badge.reject { color: var(--red); }
  .controls {
    display: flex;
    flex-wrap: wrap;
    gap: 10px;
    align-items: center;
  }
  select, button {
    background: var(--panel-2);
    color: var(--text);
    border: 1px solid var(--border);
    border-radius: 8px;
    padding: 7px 11px;
    font-size: 0.88rem;
    cursor: pointer;
  }
  button:hover:not(:disabled) { border-color: var(--accent); }
  button:disabled { opacity: 0.45; cursor: not-allowed; }
  button.primary {
    background: #14532d;
    border-color: #22c55e;
    color: #dcfce7;
    font-weight: 600;
  }
  button.danger {
    background: #450a0a;
    border-color: #ef4444;
    color: #fee2e2;
    font-weight: 600;
  }
  button.active-speed {
    border-color: var(--accent);
    color: var(--accent);
  }
  .workspace {
    display: grid;
    grid-template-columns: 1fr 290px;
    gap: 16px;
  }
  @media (max-width: 860px) {
    .workspace { grid-template-columns: 1fr; }
  }
  .card {
    background: var(--panel);
    border: 1px solid var(--border);
    border-radius: 12px;
    padding: 16px;
  }
  .meta-row {
    display: flex;
    flex-wrap: wrap;
    gap: 8px 16px;
    align-items: center;
    margin-bottom: 12px;
    font-size: 0.86rem;
    color: var(--muted);
  }
  .meta-row strong {
    color: var(--text);
    font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
  }
  .audio-row {
    display: flex;
    flex-wrap: wrap;
    gap: 10px;
    align-items: center;
    background: var(--panel-2);
    padding: 10px 12px;
    border-radius: 10px;
    margin-bottom: 14px;
  }
  audio {
    flex: 1;
    min-width: 240px;
    height: 36px;
  }
  .toggle {
    display: inline-flex;
    align-items: center;
    gap: 5px;
    font-size: 0.82rem;
    color: var(--muted);
    user-select: none;
    cursor: pointer;
  }
  label.section-label {
    display: flex;
    justify-content: space-between;
    align-items: center;
    font-size: 0.82rem;
    text-transform: uppercase;
    letter-spacing: 0.05em;
    color: var(--muted);
    margin-bottom: 6px;
  }
  textarea {
    width: 100%;
    min-height: 112px;
    background: #0b0f14;
    color: var(--text);
    border: 1px solid var(--border);
    border-radius: 10px;
    padding: 12px;
    font-size: 1.08rem;
    line-height: 1.5;
    resize: vertical;
    font-family: ui-sans-serif, -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
  }
  textarea:focus {
    outline: none;
    border-color: var(--accent);
  }
  .chip-bar {
    margin-top: 10px;
    background: var(--panel-2);
    border: 1px solid var(--border);
    border-radius: 10px;
    padding: 10px 12px;
    display: flex;
    flex-direction: column;
    gap: 7px;
  }
  .chip-group {
    display: flex;
    flex-wrap: wrap;
    gap: 6px;
    align-items: center;
  }
  .chip-group-label {
    font-size: 0.7rem;
    text-transform: uppercase;
    letter-spacing: 0.05em;
    color: var(--muted);
    min-width: 72px;
    flex-shrink: 0;
  }
  .chip-items {
    display: flex;
    flex-wrap: wrap;
    gap: 5px;
  }
  .chip {
    display: inline-flex;
    align-items: center;
    gap: 4px;
    padding: 2px 9px;
    border-radius: 999px;
    background: var(--panel);
    border: 1px solid var(--border);
    color: var(--text);
    font-size: 0.78rem;
    cursor: pointer;
    user-select: none;
    white-space: nowrap;
  }
  .chip:hover {
    border-color: var(--accent);
    color: var(--accent);
  }
  .chip.custom { background: #1b2836; }
  .chip-remove {
    display: inline-flex;
    align-items: center;
    justify-content: center;
    width: 14px;
    height: 14px;
    border-radius: 50%;
    font-size: 0.72rem;
    line-height: 1;
    color: var(--muted);
    cursor: pointer;
  }
  .chip-remove:hover {
    color: var(--red);
    background: rgba(239, 68, 68, 0.18);
  }
  .chip-add-row {
    display: flex;
    flex-wrap: wrap;
    gap: 6px;
    align-items: center;
  }
  .chip-add-row input {
    background: #0b0f14;
    border: 1px solid var(--border);
    border-radius: 8px;
    color: var(--text);
    padding: 5px 9px;
    font-size: 0.82rem;
    width: 190px;
  }
  .chip-add-row input:focus { outline: none; border-color: var(--accent); }
  .chip-add-row input.dupe { border-color: var(--amber); }
  .chip-hint {
    font-size: 0.75rem;
    color: var(--muted);
  }
  .draft-box {
    margin-top: 12px;
    background: var(--panel-2);
    border: 1px solid var(--border);
    border-radius: 9px;
    padding: 10px 12px;
    font-size: 0.94rem;
  }
  .draft-header {
    display: flex;
    justify-content: space-between;
    align-items: center;
    font-size: 0.78rem;
    color: var(--muted);
    margin-bottom: 4px;
  }
  .action-bar {
    display: flex;
    flex-wrap: wrap;
    justify-content: space-between;
    align-items: center;
    gap: 10px;
    margin-top: 14px;
  }
  .action-group {
    display: flex;
    flex-wrap: wrap;
    gap: 8px;
  }
  .queue-list {
    max-height: 560px;
    overflow-y: auto;
    display: flex;
    flex-direction: column;
    gap: 6px;
  }
  .queue-item {
    display: flex;
    justify-content: space-between;
    align-items: center;
    gap: 8px;
    padding: 7px 9px;
    border-radius: 8px;
    border: 1px solid transparent;
    background: var(--panel-2);
    font-size: 0.8rem;
    cursor: pointer;
    text-align: left;
  }
  .queue-item.active {
    border-color: var(--accent);
    background: #172838;
  }
  .queue-id {
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
    font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
  }
  .dot {
    width: 9px;
    height: 9px;
    border-radius: 50%;
    flex-shrink: 0;
  }
  .dot.pending { background: var(--amber); }
  .dot.approved { background: var(--green); }
  .dot.edited { background: var(--accent); }
  .dot.reject { background: var(--red); }
  .clip-comment {
    color: var(--amber);
    font-size: 0.8rem;
    width: 100%;
    margin-top: 2px;
  }
  .queue-flag {
    color: var(--amber);
    flex-shrink: 0;
    font-size: 0.75rem;
  }
  footer {
    margin-top: 16px;
    background: var(--panel);
    border: 1px solid var(--border);
    border-radius: 10px;
    padding: 10px 14px;
    font-size: 0.82rem;
    color: var(--muted);
  }
  kbd {
    background: var(--panel-2);
    border: 1px solid var(--border);
    border-radius: 4px;
    padding: 1px 5px;
    font-size: 0.78rem;
    color: var(--text);
    font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
  }
  .error-banner {
    display: none;
    margin-bottom: 12px;
    padding: 9px 12px;
    border-radius: 8px;
    background: #450a0a;
    border: 1px solid #ef4444;
    color: #fee2e2;
    font-size: 0.88rem;
  }
</style>
</head>
<body>
<div class="container">
  <header>
    <div>
      <h1>ATCaption — Transcript Audit Tool</h1>
      <div class="out-path" id="outPathLabel"></div>
    </div>
    <div class="controls">
      <label style="font-size:0.84rem;color:var(--muted);">
        Filter:
        <select id="filterSelect">
          <option value="pending">Pending only</option>
          <option value="flagged">Flagged (has note)</option>
          <option value="all">All clips</option>
          <option value="done">Approved / Edited</option>
          <option value="reject">Rejected</option>
        </select>
      </label>
      <label style="font-size:0.84rem;color:var(--muted);">
        Sort:
        <select id="sortSelect">
          <option value="order">Original order</option>
          <option value="confidence">Lowest confidence first</option>
          <option value="disagree">Disagreements first</option>
        </select>
      </label>
    </div>
  </header>

  <div class="stats-bar">
    <div class="stat-group">
      <span class="badge pending" id="statPending">Pending: 0</span>
      <span class="badge approved" id="statApproved">Approved: 0</span>
      <span class="badge edited" id="statEdited">Edited: 0</span>
      <span class="badge reject" id="statRejected">Rejected: 0</span>
    </div>
    <div class="stat-group" style="color:var(--muted);">
      <span id="statTotal">Total: 0</span>
      <span id="statSpeech">Approved Speech: 0.00 min</span>
    </div>
  </div>

  <div class="error-banner" id="errorBanner"></div>

  <div class="workspace">
    <div class="card" id="editorCard">
      <div class="meta-row">
        <strong id="clipTitle">—</strong>
        <span id="clipStatusBadge" class="badge pending">pending</span>
        <span id="clipMetaSource"></span>
        <span id="clipMetaTime"></span>
        <span id="clipMetaConf"></span>
        <span id="clipMetaComment" class="clip-comment"></span>
      </div>

      <div class="audio-row">
        <audio id="audioPlayer" controls preload="auto"></audio>
        <div class="action-group">
          <button type="button" class="speed-btn" data-speed="0.85">0.85x</button>
          <button type="button" class="speed-btn active-speed" data-speed="1">1.0x</button>
          <button type="button" class="speed-btn" data-speed="1.15">1.15x</button>
        </div>
        <label class="toggle"><input type="checkbox" id="autoPlayCheck" checked /> Auto-play</label>
        <label class="toggle"><input type="checkbox" id="loopCheck" /> Loop</label>
      </div>

      <label class="section-label" for="transcriptInput">
        <span>Final Audited Transcription</span>
        <span id="positionLabel">0 / 0</span>
      </label>
      <textarea id="transcriptInput" spellcheck="false" placeholder="Edit verbatim transcription here..."></textarea>

      <div class="chip-bar">
        <div class="chip-group">
          <span class="chip-group-label">Phonetics</span>
          <span class="chip-items" id="phoneticChipList"></span>
        </div>
        <div class="chip-group">
          <span class="chip-group-label">Airports</span>
          <span class="chip-items" id="airportChipList"></span>
        </div>
        <div class="chip-group">
          <span class="chip-group-label">Custom</span>
          <span class="chip-items" id="customChipList"></span>
        </div>
        <div class="chip-add-row">
          <input type="text" id="customChipInput" placeholder="Add custom chip..." maxlength="40" />
          <button type="button" id="addCustomChipBtn">Add</button>
          <span class="chip-hint">Clicking a chip replaces the highlighted text (or inserts at the cursor).</span>
        </div>
      </div>

      <div class="draft-box">
        <div class="draft-header">
          <span id="primaryDraftLabel">Primary Draft</span>
          <button type="button" id="usePrimaryBtn">Reset to Primary</button>
        </div>
        <div id="primaryDraftText"></div>
      </div>

      <div class="draft-box" id="altDraftBox" style="display:none;">
        <div class="draft-header">
          <span id="altDraftLabel">Alt Draft</span>
          <button type="button" id="useAltBtn">Use Alt Draft</button>
        </div>
        <div id="altDraftText"></div>
      </div>

      <div class="action-bar">
        <div class="action-group">
          <button type="button" id="prevBtn">&larr; Prev</button>
          <button type="button" id="nextBtn">Next &rarr;</button>
          <button type="button" id="replayBtn">Replay</button>
        </div>
        <div class="action-group">
          <button type="button" id="pendingBtn">Mark Pending</button>
          <button type="button" class="danger" id="rejectBtn">Reject Clip</button>
          <button type="button" class="primary" id="approveBtn">Approve &amp; Next</button>
        </div>
      </div>
    </div>

    <div class="card">
      <label class="section-label">
        <span>Clip Queue</span>
        <span id="queueCount">0</span>
      </label>
      <div class="queue-list" id="queueList"></div>
    </div>
  </div>

  <footer>
    <div>
      <strong>Rubric:</strong> Keep spoken phonetics + consistent digits (e.g., <code>213 Alpha November</code>, <code>runway 32</code>, <code>altimeter 30.18</code>).
      No timestamps or <code>[static]</code> tags. Reject unintelligible audio or cockpit-only monologue.
    </div>
  </footer>
</div>

<script>
const state = {
  clips: [],
  summary: {},
  filtered: [],
  currentClipId: null,
  playbackRate: 1.0,
};

const el = (id) => document.getElementById(id);

function showError(msg) {
  const banner = el("errorBanner");
  if (!msg) {
    banner.style.display = "none";
    banner.textContent = "";
    return;
  }
  banner.style.display = "block";
  banner.textContent = msg;
}

function computeFiltered() {
  const filter = el("filterSelect").value;
  const sort = el("sortSelect").value;
  let items = state.clips.filter((c) => {
    if (filter === "pending") return c.audit_status === "pending";
    if (filter === "flagged") return Boolean(c.comment);
    if (filter === "done") return c.audit_status === "approved" || c.audit_status === "edited";
    if (filter === "reject") return c.audit_status === "reject";
    return true;
  });

  items = [...items];
  if (sort === "confidence") {
    items.sort((a, b) => {
      const av = a.avg_logprob === null ? 0 : a.avg_logprob;
      const bv = b.avg_logprob === null ? 0 : b.avg_logprob;
      return av - bv;
    });
  } else if (sort === "disagree") {
    items.sort((a, b) => (b.disagrees ? 1 : 0) - (a.disagrees ? 1 : 0) || a.index - b.index);
  } else {
    items.sort((a, b) => a.index - b.index);
  }
  state.filtered = items;
}

function renderSummary() {
  const s = state.summary;
  el("outPathLabel").textContent = "Saving to: " + (s.out_csv || "");
  el("statPending").textContent = "Pending: " + (s.pending ?? 0);
  el("statApproved").textContent = "Approved: " + (s.approved ?? 0);
  el("statEdited").textContent = "Edited: " + (s.edited ?? 0);
  el("statRejected").textContent = "Rejected: " + (s.rejected ?? 0);
  el("statTotal").textContent = "Total: " + (s.total ?? 0);
  el("statSpeech").textContent = "Approved Speech: " + Number(s.approved_minutes ?? 0).toFixed(2) + " min";
}

function renderQueue() {
  const list = el("queueList");
  list.innerHTML = "";
  el("queueCount").textContent = String(state.filtered.length);
  for (const clip of state.filtered) {
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = "queue-item" + (clip.clip_id === state.currentClipId ? " active" : "");
    btn.onclick = () => selectClip(clip.clip_id, true);

    const span = document.createElement("span");
    span.className = "queue-id";
    span.textContent = clip.clip_id;

    if (clip.comment) {
      const flag = document.createElement("span");
      flag.className = "queue-flag";
      flag.textContent = "\u2691";
      flag.title = clip.comment;
      btn.appendChild(span);
      btn.appendChild(flag);
    } else {
      btn.appendChild(span);
    }

    const dot = document.createElement("span");
    dot.className = "dot " + clip.audit_status;

    btn.appendChild(dot);
    list.appendChild(btn);
  }
}

function renderCurrentClip(shouldPlay = false) {
  const idx = state.filtered.findIndex((c) => c.clip_id === state.currentClipId);
  const clip = idx >= 0 ? state.filtered[idx] : null;

  if (!clip) {
    el("clipTitle").textContent = "No clips match current filter";
    el("clipStatusBadge").textContent = "done";
    el("clipStatusBadge").className = "badge approved";
    el("clipMetaSource").textContent = "";
    el("clipMetaTime").textContent = "";
    el("clipMetaConf").textContent = "";
    el("clipMetaComment").textContent = "";
    el("positionLabel").textContent = "0 / 0";
    el("transcriptInput").value = "";
    el("primaryDraftText").textContent = "";
    el("altDraftBox").style.display = "none";
    el("audioPlayer").removeAttribute("src");
    el("audioPlayer").load();
    return;
  }

  el("clipTitle").textContent = clip.clip_id;
  const badge = el("clipStatusBadge");
  badge.textContent = clip.audit_status;
  badge.className = "badge " + clip.audit_status;

  el("clipMetaSource").textContent = [clip.airport, clip.facility, clip.source_file].filter(Boolean).join(" · ");
  el("clipMetaTime").textContent = (clip.timestamp_range ? clip.timestamp_range + " · " : "") + clip.duration_sec.toFixed(2) + "s";
  el("clipMetaConf").textContent = clip.avg_logprob !== null ? "logprob: " + clip.avg_logprob.toFixed(3) : "";
  el("clipMetaComment").textContent = clip.comment ? "\u2691 " + clip.comment : "";
  el("positionLabel").textContent = (idx + 1) + " / " + state.filtered.length;

  const initialText = clip.final_transcription || clip.primary_draft;
  el("transcriptInput").value = initialText;
  el("primaryDraftLabel").textContent = "Primary Draft (" + [clip.backend, clip.model_id].filter(Boolean).join(":") + ")";
  el("primaryDraftText").textContent = clip.primary_draft || "(empty)";

  if (clip.alt_draft) {
    el("altDraftBox").style.display = "block";
    el("altDraftLabel").textContent =
      "Alt Draft (" + (clip.alt_label || "compare") + ")" + (clip.disagrees ? " · differs" : " · matches");
    el("altDraftText").textContent = clip.alt_draft;
  } else {
    el("altDraftBox").style.display = "none";
  }

  const audio = el("audioPlayer");
  const targetSrc = "/audio/" + encodeURIComponent(clip.clip_id);
  if (!audio.src.endsWith(targetSrc)) {
    audio.src = targetSrc;
    audio.playbackRate = state.playbackRate;
    audio.loop = el("loopCheck").checked;
    audio.load();
  }
  if (shouldPlay && el("autoPlayCheck").checked) {
    audio.play().catch(() => {});
  }
}

function selectClip(clipId, shouldPlay = true) {
  state.currentClipId = clipId;
  renderQueue();
  renderCurrentClip(shouldPlay);
}

function stepClip(delta) {
  if (!state.filtered.length) return;
  const idx = state.filtered.findIndex((c) => c.clip_id === state.currentClipId);
  const nextIdx = Math.max(0, Math.min(state.filtered.length - 1, (idx < 0 ? 0 : idx) + delta));
  selectClip(state.filtered[nextIdx].clip_id, true);
}

async function submitReview(action) {
  if (!state.currentClipId) return;
  showError("");
  const currentIdx = state.filtered.findIndex((c) => c.clip_id === state.currentClipId);
  const nextCandidate = state.filtered[currentIdx + 1]?.clip_id || state.filtered[currentIdx - 1]?.clip_id || null;

  try {
    const resp = await fetch("/api/review", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        clip_id: state.currentClipId,
        action,
        final_transcription: el("transcriptInput").value,
      }),
    });
    const data = await resp.json();
    if (!resp.ok) {
      showError(data.error || "Failed to save review");
      return;
    }

    const updated = data.clip;
    const globalIdx = state.clips.findIndex((c) => c.clip_id === updated.clip_id);
    if (globalIdx >= 0) state.clips[globalIdx] = updated;
    state.summary = data.summary;

    computeFiltered();
    if (state.filtered.some((c) => c.clip_id === nextCandidate)) {
      state.currentClipId = nextCandidate;
    } else {
      state.currentClipId = state.filtered[0]?.clip_id || null;
    }
    renderSummary();
    renderQueue();
    renderCurrentClip(true);
    el("transcriptInput").focus();
  } catch (err) {
    showError("Network error saving review: " + err);
  }
}

async function loadState() {
  const resp = await fetch("/api/state");
  const data = await resp.json();
  state.clips = data.clips;
  state.summary = data.summary;
  computeFiltered();
  if (!state.filtered.length && el("filterSelect").value === "pending" && state.clips.length) {
    el("filterSelect").value = "all";
    computeFiltered();
  }
  state.currentClipId = state.filtered[0]?.clip_id || null;
  renderSummary();
  renderQueue();
  renderCurrentClip(false);
}

el("filterSelect").onchange = () => {
  computeFiltered();
  if (!state.filtered.some((c) => c.clip_id === state.currentClipId)) {
    state.currentClipId = state.filtered[0]?.clip_id || null;
  }
  renderQueue();
  renderCurrentClip(false);
};

el("sortSelect").onchange = () => {
  computeFiltered();
  renderQueue();
  renderCurrentClip(false);
};

el("loopCheck").onchange = () => {
  el("audioPlayer").loop = el("loopCheck").checked;
};

document.querySelectorAll(".speed-btn").forEach((btn) => {
  btn.onclick = () => {
    state.playbackRate = parseFloat(btn.dataset.speed);
    el("audioPlayer").playbackRate = state.playbackRate;
    document.querySelectorAll(".speed-btn").forEach((b) => b.classList.remove("active-speed"));
    btn.classList.add("active-speed");
  };
});

el("usePrimaryBtn").onclick = () => {
  const clip = state.clips.find((c) => c.clip_id === state.currentClipId);
  if (clip) el("transcriptInput").value = clip.primary_draft;
};
el("useAltBtn").onclick = () => {
  const clip = state.clips.find((c) => c.clip_id === state.currentClipId);
  if (clip && clip.alt_draft) el("transcriptInput").value = clip.alt_draft;
};

// ---------------------------------------------------------------------------
// Quick-insert chips: clicking a chip replaces the textarea selection (or
// inserts at the cursor) with NATO phonetics, common airport names, or
// user-defined custom chips. Custom chips persist in localStorage.
// ---------------------------------------------------------------------------
const PHONETIC_CHIPS = [
  "Alpha", "Bravo", "Charlie", "Delta", "Echo", "Foxtrot", "Golf", "Hotel",
  "India", "Juliett", "Kilo", "Lima", "Mike", "November", "Oscar", "Papa",
  "Quebec", "Romeo", "Sierra", "Tango", "Uniform", "Victor", "Whiskey",
  "X-ray", "Yankee", "Zulu",
];
const AIRPORT_CHIPS = ["San Martin", "Palo Alto", "Long Beach"];
const CUSTOM_CHIPS_KEY = "atcaption.audit.customChips";

let customChips = (() => {
  try {
    const parsed = JSON.parse(localStorage.getItem(CUSTOM_CHIPS_KEY) || "[]");
    return Array.isArray(parsed) ? parsed.filter((c) => typeof c === "string" && c.trim()) : [];
  } catch {
    return [];
  }
})();

function saveCustomChips() {
  try {
    localStorage.setItem(CUSTOM_CHIPS_KEY, JSON.stringify(customChips));
  } catch {
    /* storage unavailable (private mode): chips stay session-only */
  }
}

function replaceSelectionWith(text) {
  const ta = el("transcriptInput");
  const start = ta.selectionStart;
  const end = ta.selectionEnd;
  ta.value = ta.value.slice(0, start) + text + ta.value.slice(end);
  const cursor = start + text.length;
  ta.focus();
  ta.setSelectionRange(cursor, cursor);
}

function makeChip(text, removable) {
  const chip = document.createElement("span");
  chip.className = "chip" + (removable ? " custom" : "");
  chip.appendChild(document.createTextNode(text));
  chip.title = removable
    ? "Replace selected text / insert at cursor (click \u00d7 to remove)"
    : "Replace selected text / insert at cursor";
  // preventDefault on mousedown keeps the textarea focused so its selection
  // survives the chip click.
  chip.addEventListener("mousedown", (e) => e.preventDefault());
  chip.addEventListener("click", () => replaceSelectionWith(text));
  if (removable) {
    const remove = document.createElement("span");
    remove.className = "chip-remove";
    remove.textContent = "\u00d7";
    remove.title = "Remove custom chip";
    remove.addEventListener("mousedown", (e) => {
      e.preventDefault();
      e.stopPropagation();
    });
    remove.addEventListener("click", (e) => {
      e.stopPropagation();
      customChips = customChips.filter((c) => c !== text);
      saveCustomChips();
      renderCustomChips();
    });
    chip.appendChild(remove);
  }
  return chip;
}

function renderCustomChips() {
  const list = el("customChipList");
  list.replaceChildren();
  for (const text of customChips) {
    list.appendChild(makeChip(text, true));
  }
}

function initChips() {
  const phonetics = el("phoneticChipList");
  for (const word of PHONETIC_CHIPS) phonetics.appendChild(makeChip(word, false));
  const airports = el("airportChipList");
  for (const name of AIRPORT_CHIPS) airports.appendChild(makeChip(name, false));
  renderCustomChips();

  const input = el("customChipInput");
  const addChip = () => {
    const text = input.value.trim();
    if (!text) return;
    const dupe = [...PHONETIC_CHIPS, ...AIRPORT_CHIPS, ...customChips]
      .some((existing) => existing.toLowerCase() === text.toLowerCase());
    if (dupe) {
      input.classList.add("dupe");
      setTimeout(() => input.classList.remove("dupe"), 700);
      return;
    }
    customChips.push(text);
    saveCustomChips();
    renderCustomChips();
    input.value = "";
    input.focus();
  };
  el("addCustomChipBtn").onclick = addChip;
  input.addEventListener("keydown", (e) => {
    if (e.key === "Enter") {
      e.preventDefault();
      addChip();
    }
  });
}

initChips();

el("prevBtn").onclick = () => stepClip(-1);
el("nextBtn").onclick = () => stepClip(1);
el("replayBtn").onclick = () => {
  const audio = el("audioPlayer");
  audio.currentTime = 0;
  audio.play().catch(() => {});
};
el("pendingBtn").onclick = () => submitReview("pending");
el("rejectBtn").onclick = () => submitReview("reject");
el("approveBtn").onclick = () => submitReview("approve");

loadState();
</script>
</body>
</html>
"""


def make_audit_server(
    session: AuditSession,
    host: str = "127.0.0.1",
    port: int = 8765,
) -> ThreadingHTTPServer:
    """Create a ThreadingHTTPServer bound to the provided AuditSession."""

    class AuditHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

        def _send_json(self, status: int, payload: dict[str, Any]) -> None:
            body = json.dumps(payload).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            if parsed.path == "/":
                body = _HTML_PAGE.encode("utf-8")
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return

            if parsed.path == "/api/state":
                self._send_json(HTTPStatus.OK, session.get_state_payload())
                return

            if parsed.path.startswith("/audio/"):
                clip_id = urllib.parse.unquote(parsed.path[len("/audio/") :])
                try:
                    wav_path = session.get_wav_path(clip_id)
                except KeyError:
                    self.send_error(HTTPStatus.NOT_FOUND, "Clip not found")
                    return
                if not wav_path.exists():
                    self.send_error(HTTPStatus.NOT_FOUND, f"WAV missing: {wav_path}")
                    return

                data = wav_path.read_bytes()
                total = len(data)
                range_header = self.headers.get("Range")
                if range_header and range_header.startswith("bytes="):
                    spec = range_header[len("bytes=") :].split(",")[0].strip()
                    start_str, _, end_str = spec.partition("-")
                    start = int(start_str) if start_str else 0
                    end = int(end_str) if end_str else total - 1
                    end = min(end, total - 1)
                    if 0 <= start <= end < total:
                        chunk = data[start : end + 1]
                        self.send_response(HTTPStatus.PARTIAL_CONTENT)
                        self.send_header("Content-Type", "audio/wav")
                        self.send_header("Accept-Ranges", "bytes")
                        self.send_header("Content-Range", f"bytes {start}-{end}/{total}")
                        self.send_header("Content-Length", str(len(chunk)))
                        self.end_headers()
                        self.wfile.write(chunk)
                        return

                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "audio/wav")
                self.send_header("Accept-Ranges", "bytes")
                self.send_header("Content-Length", str(total))
                self.end_headers()
                self.wfile.write(data)
                return

            self.send_error(HTTPStatus.NOT_FOUND, "Not found")

        def do_POST(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            if parsed.path != "/api/review":
                self.send_error(HTTPStatus.NOT_FOUND, "Not found")
                return

            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length)
            try:
                payload = json.loads(raw.decode("utf-8"))
                result = session.apply_review(
                    clip_id=str(payload["clip_id"]),
                    action=str(payload["action"]),
                    final_transcription=str(payload.get("final_transcription", "")),
                )
            except KeyError as exc:
                self._send_json(HTTPStatus.NOT_FOUND, {"error": str(exc)})
                return
            except (ValueError, KeyError, json.JSONDecodeError) as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                return

            self._send_json(HTTPStatus.OK, result)

    return ThreadingHTTPServer((host, port), AuditHandler)


def run_audit_server(
    input_csv: Path,
    out_csv: Path | None = None,
    compare_csv: Path | None = None,
    staging_dir: Path | None = None,
    host: str = "127.0.0.1",
    port: int = 8765,
    open_browser: bool = True,
) -> None:
    """Start the local audit web UI and block until interrupted."""
    session = AuditSession(
        input_csv=input_csv,
        out_csv=out_csv,
        compare_csv=compare_csv,
        staging_dir=staging_dir,
    )
    server = make_audit_server(session, host=host, port=port)
    actual_port = server.server_address[1]
    url = f"http://{host}:{actual_port}/"
    print(f"ATCaption Audit UI running at {url}")
    print(f"Input:  {session.input_csv}")
    print(f"Output: {session.out_csv} (auto-saved on every decision)")
    if session.compare_csv:
        print(f"Compare:{session.compare_csv}")
    print("Press Ctrl+C to stop.")

    if open_browser:
        webbrowser.open(url)

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nAudit server stopped.")
    finally:
        server.server_close()
