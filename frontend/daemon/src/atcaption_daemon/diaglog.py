"""Diagnostic logging (REQUIREMENTS §9, task P1.11) — toggle-gated, default ON.

When enabled, the daemon records for post-flight diagnosis under one root
directory (default ``/var/lib/atcaption/logs`` on the Pi, configurable via
``settings.logs_dir``):

::

    <root>/segments/20261211T123510Z.wav    gated speech only (§9: not raw silence)
    <root>/transcripts.jsonl                one line per final
    <root>/events.jsonl                     device errors, clipping, restarts, toggles

* **transcripts.jsonl** carries exactly the §9 fields — ``utc_start``,
  ``text_final``, ``latency_ms``, ``model_version``, ``hotword_overlay_id``,
  ``settings_snapshot_hash`` — plus ``audio_file`` (the WAV to listen to) and
  ``recorded_at`` (write time).
* **events.jsonl** lines are ``{recorded_at, level, event, msg, …}``; the
  runtime funnels every ``diagnostics`` frame through here, so device errors,
  clipping warnings, capture restarts and recording toggles all land in one
  place.
* **Rolling cap (decided 2026-12-11):** segments are pruned oldest-first to
  stay under *both* ≈2 flight-hours of gated audio (230 MB at 32 KB/s) and
  512 MB total — whichever comes first — bounding SD wear. The JSONL files
  are append-only and tiny in practice (a few hundred bytes per message);
  they are not rotated.
* **Privacy (§9):** recording is indicated to the UI — the runtime emits a
  ``diagnostics`` info frame on every toggle and ``state.settings.logging``
  carries the persistent flag; a ``recording_started``/``recording_stopped``
  marker also lands in events.jsonl.
* **Durability, honestly:** JSONL lines are flushed (not fsynced) per line;
  WAVs are written directly. A power loss can truncate the last WAV or tear
  the final JSONL line — export tooling must tolerate that. fsync-per-write
  would thrash the SD for no operational gain (export is manual, §9).

Thread safety: every method takes an internal lock; callers are the capture
thread (segments), the inference worker (finals) and IPC threads (events).
A recorder failure degrades logging only — it never raises into the runtime
(the runtime additionally guards its own call sites).

Pure stdlib (``wave``, ``json``, ``hashlib``, ``threading``) — §12.4.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import sys
import threading
import time
import wave
from collections import deque
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

__all__ = [
    "DEFAULT_LOGS_DIR",
    "DEFAULT_MAX_AUDIO_SEC",
    "DEFAULT_MAX_BYTES",
    "DiagnosticRecorder",
    "default_logs_dir",
    "settings_snapshot_hash",
]

_LOG = logging.getLogger("atcaption_daemon.diaglog")

#: §9 default location on the Pi (configurable via ``settings.logs_dir``).
DEFAULT_LOGS_DIR = Path("/var/lib/atcaption/logs")


def default_logs_dir() -> Path:
    """Platform-appropriate default log root (§9).

    Uses ``/var/lib/atcaption/logs`` on Linux (Raspberry Pi) and an
    XDG state directory on macOS dev hosts so default-ON logging is writable
    without root permissions.
    """
    if sys.platform.startswith("linux"):
        return DEFAULT_LOGS_DIR
    xdg = os.environ.get("XDG_STATE_HOME")
    base = Path(xdg) if xdg else Path.home() / ".local" / "state"
    return base / "atcaption" / "logs"

#: Rolling cap: ≈2 flight-hours of gated audio (16 kHz × 2 B = 32 KB/s).
DEFAULT_MAX_AUDIO_SEC = 2 * 3600
#: …or 512 MB of segments, whichever comes first.
DEFAULT_MAX_BYTES = 512 * 1024 * 1024

_SEGMENTS_DIRNAME = "segments"
_TRANSCRIPTS_FILENAME = "transcripts.jsonl"
_EVENTS_FILENAME = "events.jsonl"


def utc_now_z(seconds_offset: float = 0.0) -> str:
    """ISO-8601 UTC with ``Z`` (contract convention), optionally in the past."""
    dt = datetime.fromtimestamp(time.time() - seconds_offset, tz=timezone.utc)
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def settings_snapshot_hash(settings: Any) -> str:
    """12-hex snapshot of the settings dict (§9 ``settings_snapshot_hash``).

    Canonical JSON (sorted keys) → SHA-256 → first 12 chars. Two runs with
    identical settings hash identically; any change (even squelch jitter from
    a command) changes it.
    """
    payload = json.dumps(settings.to_dict(), sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:12]


def _compact_z(utc_start: str) -> str:
    """``2026-12-11T12:35:10Z`` → ``20261211T123510Z`` (filename-safe, sorts)."""
    return utc_start.replace(":", "").replace("-", "")


class DiagnosticRecorder:
    """Gated WAV/JSONL recorder under ``root`` (§9). Not started → no-ops."""

    def __init__(
        self,
        root: Path | str,
        *,
        max_bytes: int = DEFAULT_MAX_BYTES,
        max_audio_sec: float = DEFAULT_MAX_AUDIO_SEC,
        logger: logging.Logger | None = None,
    ) -> None:
        self._root = Path(root)
        self._max_bytes = int(max_bytes)
        self._max_audio_sec = float(max_audio_sec)
        self._log = logger or _LOG

        self._lock = threading.RLock()
        self._started = False
        self._segments_dir: Path | None = None
        self._transcripts_fh: Any = None
        self._events_fh: Any = None
        # Oldest-first ledger of segment files: (path, audio_sec, bytes).
        self._ledger: deque[tuple[Path, float, int]] = deque()
        self._ledger_bytes = 0
        self._ledger_sec = 0.0
        self._segments_written = 0
        self._segments_pruned = 0

    # -- lifecycle -----------------------------------------------------------------

    @property
    def root(self) -> Path:
        return self._root

    @property
    def enabled(self) -> bool:
        with self._lock:
            return self._started

    @property
    def segments_dir(self) -> Path | None:
        with self._lock:
            return self._segments_dir

    def start(self) -> None:
        """Create the layout and resume cap accounting. Raises OSError if the
        root is unwritable (the runtime degrades to a warn diagnostic)."""
        with self._lock:
            if self._started:
                return
            seg_dir = self._root / _SEGMENTS_DIRNAME
            seg_dir.mkdir(parents=True, exist_ok=True)
            self._segments_dir = seg_dir
            t_fh = (self._root / _TRANSCRIPTS_FILENAME).open("a", encoding="utf-8")
            try:
                e_fh = (self._root / _EVENTS_FILENAME).open("a", encoding="utf-8")
            except OSError:
                t_fh.close()
                raise
            self._transcripts_fh = t_fh
            self._events_fh = e_fh
            self._scan_existing(seg_dir)
            self._started = True
            self._log.info("diagnostic recorder started at %s", self._root)

    def stop(self) -> None:
        with self._lock:
            self._started = False
            self._segments_dir = None
            for fh in (self._transcripts_fh, self._events_fh):
                if fh is not None:
                    try:
                        fh.flush()
                        fh.close()
                    except OSError:
                        pass
            self._transcripts_fh = None
            self._events_fh = None

    # -- recording -------------------------------------------------------------------

    def record_segment(self, pcm: bytes, *, duration_sec: float, utc_start: str) -> str | None:
        """Write one gated utterance as a WAV; return its filename (or None).

        Filename derives from ``utc_start`` (collision-suffixed) so the
        directory sorts chronologically — that order is the prune order.
        """
        with self._lock:
            if not self._started or self._segments_dir is None:
                return None
            stem = _compact_z(utc_start) or "segment"
            path = self._segments_dir / f"{stem}.wav"
            n = 2
            while path.exists():
                path = self._segments_dir / f"{stem}-{n}.wav"
                n += 1
            try:
                with wave.open(str(path), "wb") as wf:
                    wf.setnchannels(1)
                    wf.setsampwidth(2)
                    wf.setframerate(16_000)
                    wf.writeframes(pcm)
                size = path.stat().st_size
            except OSError as exc:
                self._log.warning("segment write failed: %s", exc)
                return None
            self._ledger.append((path, float(duration_sec), size))
            self._ledger_bytes += size
            self._ledger_sec += float(duration_sec)
            self._segments_written += 1
            self._enforce_cap_locked()
            return path.name

    def record_final(
        self,
        *,
        utc_start: str,
        text_final: str,
        latency_ms: int | None,
        model_version: str,
        hotword_overlay_id: str | None,
        settings_hash: str,
        audio_file: str | None = None,
    ) -> None:
        """One transcripts.jsonl line — the exact §9 field set (+correlation)."""
        self._append_jsonl(
            "transcripts",
            {
                "utc_start": utc_start,
                "text_final": text_final,
                "latency_ms": latency_ms,
                "model_version": model_version,
                "hotword_overlay_id": hotword_overlay_id,
                "settings_snapshot_hash": settings_hash,
                "audio_file": audio_file,
                "recorded_at": utc_now_z(),
            },
            "transcript",
        )

    def record_event(self, level: str, msg: str, *, event: str = "diagnostics", **extra: Any) -> None:
        """One events.jsonl line (device errors, clipping, restarts, toggles)."""
        self._append_jsonl(
            "events",
            {"recorded_at": utc_now_z(), "level": level, "event": event, "msg": msg, **extra},
            event,
        )

    # -- statistics (diagnostics screen / tests) ------------------------------------------

    def stats(self) -> dict[str, Any]:
        with self._lock:
            return {
                "started": self._started,
                "root": str(self._root),
                "segments_written": self._segments_written,
                "segments_pruned": self._segments_pruned,
                "segments_kept": len(self._ledger),
                "segment_bytes": self._ledger_bytes,
                "segment_audio_sec": round(self._ledger_sec, 1),
            }

    # -- internals -------------------------------------------------------------------------

    def _append_jsonl(self, stream: str, doc: dict[str, Any], event: str) -> None:
        try:
            with self._lock:
                if not self._started:
                    return
                fh = self._transcripts_fh if stream == "transcripts" else self._events_fh
                if fh is None:
                    return
                fh.write(json.dumps(doc, ensure_ascii=False) + "\n")
                fh.flush()  # crash-resilient; NOT fsync (SD wear, §9 note)
        except (OSError, ValueError) as exc:
            self._log.warning("event log write failed (%s): %s", event, exc)

    def _scan_existing(self, seg_dir: Path) -> None:
        """Resume cap accounting across daemon restarts (oldest files first)."""
        for path in sorted(seg_dir.glob("*.wav")):
            try:
                size = path.stat().st_size
                with wave.open(str(path), "rb") as wf:
                    dur = wf.getnframes() / float(wf.getframerate() or 16_000)
            except (OSError, wave.Error):
                dur, size = 0.0, 0  # unreadable leftover: keep, count as zero
            self._ledger.append((path, dur, size))
            self._ledger_bytes += size
            self._ledger_sec += dur
        if self._ledger:
            self._enforce_cap_locked()

    def _enforce_cap_locked(self) -> None:
        """Prune oldest-first until under BOTH caps (§9 rolling cap)."""
        while self._ledger and (
            self._ledger_bytes > self._max_bytes or self._ledger_sec > self._max_audio_sec
        ):
            path, dur, size = self._ledger[0]
            try:
                path.unlink(missing_ok=True)
            except OSError as exc:
                self._log.warning("cap prune failed for %s: %s", path.name, exc)
                break
            self._ledger.popleft()
            self._segments_pruned += 1
            self._ledger_bytes -= size
            self._ledger_sec -= dur
