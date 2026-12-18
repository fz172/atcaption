"""Latest-release CrispASR draft transcription pipeline for ``atcaption-train``.

Auto-resolves the latest promoted release GGUF under ``releases/model/`` (with
provenance from ``train_summary.json``), serves one persistent ``crispasr --server``
process across clips, injects per-airport 5-layer hotword stacks from ``config/``,
optionally merges historical ADS-B traffic + rolling session callsign memory, and
applies training-compatible post-processing (all cockpit repair/formatting plugins
except ``callsign_taxiway_compact`` and ``altimeter_format``).
"""

from __future__ import annotations

import csv
import http.client
import io
import json
import math
import os
import shutil
import socket
import subprocess
import tempfile
import time
import urllib.error
import urllib.request
import wave
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from tqdm import tqdm

from atcaption import airports as airports_mod
from atcaption import postprocess as pp
from atcaption.manifest_jobs import select_evenly_across_sources
from atcaption.metadata import DRAFT_FIELDNAMES
from atcaption.normalize import normalize_transcript
from atcaption.transcribers.degeneration import audio_duration_sec, guard_transcript

__all__ = [
    "CrispAsrServerClient",
    "DEFAULT_HOTWORD_BOOST",
    "DEFAULT_HOTWORD_RADIUS_NM",
    "DEFAULT_TRAINING_DISABLED_PLUGINS",
    "RollingSessionMemory",
    "TrainingAdsbIndex",
    "TrainingHotwordContext",
    "TrainingHotwordResolver",
    "resolve_crispasr_binary",
    "resolve_latest_released_model",
    "run_crispasr_draft_transcription",
]

KM_PER_NM = 1.852
DEFAULT_HOTWORD_RADIUS_NM = 50.0
DEFAULT_HOTWORD_BOOST = 2.0
DEFAULT_OVERLAY_TOP_K = 12
DEFAULT_OVERLAY_TYPES = frozenset(
    {"small_airport", "medium_airport", "large_airport", "seaplane_base", "balloonport"}
)
DEFAULT_TRAINING_DISABLED_PLUGINS = ("callsign_taxiway_compact", "altimeter_format")


def _find_repo_root(start: Path | None = None) -> Path:
    anchor = (start or Path(__file__)).resolve()
    for cand in (anchor, *anchor.parents):
        if (cand / "pyproject.toml").is_file() and (cand / "config").is_dir():
            return cand
    return Path.cwd()


def resolve_crispasr_binary(
    binary: str | Path | None = None,
    *,
    repo_root: Path | None = None,
) -> Path:
    """Locate the ``crispasr`` executable."""
    root = repo_root or _find_repo_root()
    cli_bin: str | Path | None = (
        binary
        or os.environ.get("CRISPASR_BIN")
        or shutil.which("crispasr")
        or (root / "models" / "crispasr" / "crispasr")
    )
    path = Path(cli_bin)
    if not path.is_file():
        raise FileNotFoundError(
            f"crispasr binary not found ({path}). Pass --crispasr-bin or set CRISPASR_BIN."
        )
    return path


def resolve_latest_released_model(
    explicit_model: str | Path | None = None,
    *,
    repo_root: Path | None = None,
) -> tuple[Path, str, str]:
    """Return ``(model_path, model_id, default_transcript_mode)``.

    When ``explicit_model`` is omitted or ``"latest"``/``"auto"``, resolves
    ``releases/model/`` (using ``train_summary.json`` for ``model_id`` and
    ``transcript_mode`` when available), falling back to the newest
    ``models/runs/*/model-q8_0.gguf`` or the base Cohere Nano GGUF.
    """
    root = repo_root or _find_repo_root()
    if explicit_model is not None and str(explicit_model).strip().lower() not in (
        "",
        "latest",
        "auto",
    ):
        p = Path(explicit_model)
        if not p.is_file():
            raise FileNotFoundError(f"Model file not found: {p}")
        return p, p.stem, "clean"

    rel_dir = root / "releases" / "model"
    summary_path = rel_dir / "train_summary.json"
    summary: dict[str, Any] = {}
    if summary_path.is_file():
        try:
            summary = json.loads(summary_path.read_text(encoding="utf-8"))
        except ValueError:
            summary = {}

    model_path: Path | None = None
    candidates: list[Path] = [rel_dir / "model-q8_0.gguf"]
    art_quant = (summary.get("artifacts") or {}).get("gguf_quant")
    if isinstance(art_quant, str) and art_quant.strip():
        candidates.append(rel_dir / Path(art_quant).name)
    if rel_dir.is_dir():
        quant_ggufs = sorted(
            p for p in rel_dir.glob("*.gguf") if p.name != "model-f16.gguf"
        )
        candidates.extend(quant_ggufs)
        candidates.append(rel_dir / "model-f16.gguf")
    for cand in candidates:
        if cand.is_file():
            model_path = cand
            break

    model_id = ""
    cfg = summary.get("config") or {}
    if isinstance(cfg.get("out_dir"), str) and cfg["out_dir"].strip():
        model_id = Path(cfg["out_dir"].strip()).name
    transcript_mode = str(summary.get("transcript_mode") or "clean").strip() or "clean"
    if transcript_mode not in ("clean", "verbatim"):
        transcript_mode = "clean"

    if model_path is None:
        runs_dir = root / "models" / "runs"
        if runs_dir.is_dir():
            run_ggufs = sorted(
                runs_dir.glob("*/model-q8_0.gguf"),
                key=lambda p: p.stat().st_mtime,
                reverse=True,
            )
            if run_ggufs:
                model_path = run_ggufs[0]
                model_id = model_path.parent.name

    if model_path is None:
        base_gguf = root / "models" / "crispasr" / "cohere-transcribe-2-nano-q8_0.gguf"
        if base_gguf.is_file():
            model_path = base_gguf
            model_id = base_gguf.stem

    if model_path is None:
        raise FileNotFoundError(
            f"No released GGUF model found under {rel_dir} (or models/runs/*/model-q8_0.gguf)."
        )
    if not model_id:
        model_id = model_path.stem
    return model_path, model_id, transcript_mode


def _parse_hotword_file(path: Path) -> list[str]:
    """One phrase per line; ``#`` comments and blanks skipped.

    Per-phrase ``^N`` boost suffixes are passed through untouched: the CrispASR
    runtime parses them in server mode as endpoint bonuses (the request-level
    ``hotwords_boost`` stays the start/continuation default for every phrase).
    """
    if not path.is_file():
        return []
    phrases: list[str] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        phrases.append(s)
    return phrases


def _dedup(phrases: Sequence[str]) -> tuple[str, ...]:
    seen: set[str] = set()
    out: list[str] = []
    for p in phrases:
        if p and p not in seen:
            seen.add(p)
            out.append(p)
    return tuple(out)


def _ident_candidates(ident: str) -> tuple[str, ...]:
    key = (ident or "").strip().upper()
    if not key or key == "UNKNOWN":
        return ()
    cands = [key]
    if len(key) == 3:
        cands.append(f"K{key}")
        if key.isalpha():
            cands.append(f"P{key}")
    elif len(key) == 4 and key.startswith("K"):
        cands.append(key[1:])
    return tuple(cands)


@dataclass(frozen=True, slots=True)
class TrainingHotwordContext:
    """Resolved per-airport 5-layer hotwords and post-processing context."""

    hotwords: tuple[str, ...]
    boost: float
    active_airport: str | None
    nearby_airports: tuple[str, ...]
    active_runways: tuple[str, ...]
    active_frequencies: tuple[str, ...]
    active_taxiways: tuple[str, ...]
    lat: float | None = None
    lon: float | None = None


class TrainingHotwordResolver:
    """Build per-airport hotword + context snapshots from ``config/``."""

    def __init__(self, config_dir: Path | None = None) -> None:
        base = config_dir if config_dir is not None else (_find_repo_root() / "config")
        self.config_dir = Path(base)
        self._atc = _parse_hotword_file(self.config_dir / "atc_hotwords.txt")
        self._airlines = _parse_hotword_file(self.config_dir / "aircraft_airlines_hotwords.txt")
        self._records: list[airports_mod.AirportRecord] = []
        self._overlay_records: list[airports_mod.AirportRecord] = []
        self._by_ident: dict[str, airports_mod.AirportRecord] = {}
        self._runways: dict[str, tuple[str, ...]] = {}
        self._frequencies: dict[str, tuple[str, ...]] = {}
        self._taxiways: dict[str, tuple[str, ...]] = {}

        coords_path = self.config_dir / "airport_coords.csv"
        if coords_path.is_file():
            self._records = airports_mod.load_airport_index(coords_path)
            self._overlay_records = [
                r for r in self._records if r.type in DEFAULT_OVERLAY_TYPES
            ]
            for rec in self._records:
                k = rec.ident.strip().upper()
                if k and k not in self._by_ident:
                    self._by_ident[k] = rec
            self._runways = airports_mod.load_runways_index(self.config_dir / "airport_runways.csv")
            self._frequencies = airports_mod.load_frequencies_index(
                self.config_dir / "airport_frequencies.csv"
            )
            self._taxiways = airports_mod.load_taxiways_index(
                self.config_dir / "airport_taxiways.csv"
            )

    def _lookup_map(self, mapping: dict[str, tuple[str, ...]], ident: str) -> tuple[str, ...]:
        for cand in _ident_candidates(ident):
            val = mapping.get(cand)
            if val:
                return val
        return ()

    def resolve(
        self,
        airport_ident: str | None,
        *,
        radius_nm: float = DEFAULT_HOTWORD_RADIUS_NM,
        top_k: int = DEFAULT_OVERLAY_TOP_K,
        boost: float = DEFAULT_HOTWORD_BOOST,
        include_static: bool = True,
        extra_hotwords: Sequence[str] = (),
    ) -> TrainingHotwordContext:
        phrases: list[str] = []
        if include_static:
            phrases.extend(self._atc)
            phrases.extend(self._airlines)

        rec: airports_mod.AirportRecord | None = None
        for cand in _ident_candidates(airport_ident or ""):
            rec = self._by_ident.get(cand)
            if rec is not None:
                break

        active_airport: str | None = None
        nearby_airports: tuple[str, ...] = ()
        active_runways: tuple[str, ...] = ()
        active_frequencies: tuple[str, ...] = ()
        active_taxiways: tuple[str, ...] = ()
        lat: float | None = None
        lon: float | None = None

        if rec is not None:
            lat, lon = rec.lat, rec.lon
            active_airport = airports_mod.hotword_phrase(rec.spoken_name)
            if self._overlay_records:
                near = airports_mod.find_airports_near(
                    self._overlay_records,
                    rec.lat,
                    rec.lon,
                    radius_nm * KM_PER_NM,
                    top_k,
                )
                nearby_airports = _dedup(
                    airports_mod.hotword_phrase(r.spoken_name) for r, _ in near
                )
                phrases.extend(nearby_airports)
            elif active_airport:
                phrases.append(active_airport)
            active_runways = self._lookup_map(self._runways, rec.ident)
            active_frequencies = self._lookup_map(self._frequencies, rec.ident)
            active_taxiways = self._lookup_map(self._taxiways, rec.ident)

        phrases.extend(extra_hotwords)
        return TrainingHotwordContext(
            hotwords=_dedup(phrases),
            boost=float(boost),
            active_airport=active_airport,
            nearby_airports=nearby_airports,
            active_runways=active_runways,
            active_frequencies=active_frequencies,
            active_taxiways=active_taxiways,
            lat=lat,
            lon=lon,
        )


def _haversine_nm(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2.0) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2.0) ** 2
    return 2.0 * 3440.065 * math.asin(min(1.0, math.sqrt(a)))


class TrainingAdsbIndex:
    """Lookup nearby active callsigns from cached ``adsblol`` trace JSON files."""

    def __init__(self, paths: Sequence[Path] = ()) -> None:
        self._aircraft: list[dict[str, Any]] = []
        for path in paths:
            p = Path(path)
            if not p.is_file():
                raise FileNotFoundError(f"ADS-B cache file not found: {p}")
            data = json.loads(p.read_text(encoding="utf-8"))
            self._aircraft.extend(data.get("aircraft") or [])

    def __bool__(self) -> bool:
        return bool(self._aircraft)

    def active_callsigns(
        self,
        *,
        t_center: float | None,
        lat: float | None = None,
        lon: float | None = None,
        half_window_sec: float = 180.0,
        max_dist_nm: float = 15.0,
        cap: int = 30,
    ) -> tuple[str, ...]:
        if not self._aircraft or t_center is None:
            return ()
        t_lo = t_center - half_window_sec
        t_hi = t_center + half_window_sec
        matched: list[tuple[float, list[str]]] = []
        for ac in self._aircraft:
            best_dist = float("inf")
            hits = False
            for pt in ac.get("points") or ():
                if len(pt) < 3:
                    continue
                t_ep = float(pt[0])
                if not (t_lo <= t_ep <= t_hi):
                    continue
                if lat is not None and lon is not None:
                    dist = _haversine_nm(lat, lon, float(pt[1]), float(pt[2]))
                elif len(pt) >= 5 and isinstance(pt[4], (int, float)):
                    dist = float(pt[4])
                else:
                    dist = 0.0
                if dist <= max_dist_nm:
                    hits = True
                    if dist < best_dist:
                        best_dist = dist
            if not hits:
                continue
            ids: list[str] = []
            for fl in ac.get("flights") or ():
                c = str(fl).strip().upper()
                if c and c not in ids:
                    ids.append(c)
            reg = str(ac.get("reg") or "").strip().upper()
            if reg and reg not in ids:
                ids.append(reg)
            if ids:
                matched.append((best_dist, ids))
        matched.sort(key=lambda item: item[0])
        out: list[str] = []
        seen: set[str] = set()
        for _dist, ids in matched:
            for cs in ids:
                if cs not in seen:
                    seen.add(cs)
                    out.append(cs)
                    if len(out) >= cap:
                        return tuple(out)
        return tuple(out)


class RollingSessionMemory:
    """Rolling TTL memory of repeated high-confidence N-tails within one batch session."""

    def __init__(self, *, ttl_sec: float = 300.0, min_hits: int = 2, max_entries: int = 20) -> None:
        self._ttl_sec = max(1.0, float(ttl_sec))
        self._min_hits = max(1, int(min_hits))
        self._max_entries = max(1, int(max_entries))
        self._entries: dict[str, list[float | int]] = {}

    def _prune(self, now_sec: float) -> None:
        expired = [k for k, (ts, _hits) in self._entries.items() if (now_sec - ts) > self._ttl_sec]
        for k in expired:
            del self._entries[k]

    def active_tails(self, now_sec: float) -> tuple[str, ...]:
        self._prune(now_sec)
        eligible = [
            (tail, ts, hits)
            for tail, (ts, hits) in self._entries.items()
            if hits >= self._min_hits
        ]
        eligible.sort(key=lambda item: (item[1], item[2]), reverse=True)
        return tuple(item[0] for item in eligible[: self._max_entries])

    def observe(self, text: str, now_sec: float) -> None:
        if not text:
            return
        self._prune(now_sec)
        for tail in dict.fromkeys(pp.extract_high_confidence_n_tails(text)):
            cur = self._entries.get(tail)
            if cur is None:
                self._entries[tail] = [now_sec, 1]
            else:
                cur[0] = now_sec
                cur[1] += 1


def _pick_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


class CrispAsrServerClient:
    """Persistent ``crispasr --server`` context manager with per-request hotwords."""

    def __init__(
        self,
        model: Path,
        *,
        binary: Path | None = None,
        transcript_mode: str = "clean",
        language: str = "en",
        beam_size: int = 1,
        threads: int | None = None,
        timeout_sec: float = 30.0,
    ) -> None:
        self._bin = resolve_crispasr_binary(binary)
        self._model = Path(model)
        self._transcript_mode = transcript_mode
        self._language = language
        self._beam_size = beam_size
        self._threads = threads
        self._timeout = timeout_sec
        self._port = 0
        self._proc: subprocess.Popen[bytes] | None = None
        self._stderr_file: Any = None
        self._conn: http.client.HTTPConnection | None = None

    def __enter__(self) -> CrispAsrServerClient:
        self._port = _pick_free_port()
        cmd = [
            str(self._bin),
            "--server",
            "-m",
            str(self._model),
            "-l",
            self._language,
            "--host",
            "127.0.0.1",
            "--port",
            str(self._port),
            "--transcript-mode",
            self._transcript_mode,
        ]
        if self._threads:
            cmd.extend(["-t", str(self._threads)])
        self._stderr_file = tempfile.TemporaryFile()
        self._proc = subprocess.Popen(
            cmd,
            stdout=subprocess.DEVNULL,
            stderr=self._stderr_file,
        )
        deadline = time.monotonic() + 120.0
        health_url = f"http://127.0.0.1:{self._port}/health"
        while time.monotonic() < deadline:
            if self._proc.poll() is not None:
                rc = self._proc.returncode
                self._stderr_file.seek(0)
                stderr = self._stderr_file.read().decode("utf-8", "replace")
                self.__exit__(None, None, None)
                raise RuntimeError(f"crispasr --server exited early ({rc}): {stderr[-500:]}")
            try:
                with urllib.request.urlopen(health_url, timeout=1.5) as resp:
                    doc = json.loads(resp.read().decode("utf-8"))
                if doc.get("status") == "ok":
                    self._conn = http.client.HTTPConnection("127.0.0.1", self._port, timeout=self._timeout)
                    return self
            except (urllib.error.URLError, OSError, ValueError):
                time.sleep(0.15)
        self.__exit__(None, None, None)
        raise RuntimeError("Timed out waiting for crispasr --server /health")

    def __exit__(self, *args: object) -> None:
        if self._conn is not None:
            try:
                self._conn.close()
            except OSError:
                pass
            self._conn = None
        if self._proc is not None:
            if self._proc.poll() is None:
                self._proc.terminate()
                try:
                    self._proc.wait(timeout=5.0)
                except subprocess.TimeoutExpired:
                    self._proc.kill()
                    self._proc.wait()
            self._proc = None
        if self._stderr_file is not None:
            try:
                self._stderr_file.close()
            except OSError:
                pass
            self._stderr_file = None

    def transcribe_wav(
        self,
        wav_path: Path,
        *,
        hotwords: Sequence[str] = (),
        hotwords_boost: float | None = None,
    ) -> tuple[str, float, float, bool]:
        """Return ``(guarded_text, latency_sec, duration_sec, truncated)``."""
        wav_bytes = wav_path.read_bytes()
        dur = audio_duration_sec(wav_path)
        if not dur and len(wav_bytes) > 44:
            with wave.open(io.BytesIO(wav_bytes), "rb") as wf:
                dur = wf.getnframes() / float(wf.getframerate() or 16000)

        boundary = f"----atcaptiontrain{os.urandom(12).hex()}"
        parts: list[bytes] = [
            (
                f"--{boundary}\r\n"
                f'Content-Disposition: form-data; name="file"; filename="{wav_path.name}"\r\n'
                "Content-Type: audio/x-wav\r\n\r\n"
            ).encode("utf-8"),
            wav_bytes,
            b"\r\n",
        ]

        def add_field(name: str, val: str) -> None:
            parts.append(
                f"--{boundary}\r\n"
                f'Content-Disposition: form-data; name="{name}"\r\n\r\n'
                f"{val}\r\n".encode("utf-8")
            )

        if hotwords:
            csv_hw = ",".join(h.strip() for h in hotwords if h and h.strip())
            if csv_hw:
                add_field("hotwords", csv_hw)
        if hotwords_boost is not None:
            add_field("hotwords_boost", repr(float(hotwords_boost)))
        add_field("beam_size", str(self._beam_size))
        add_field("language", self._language)
        parts.append(f"--{boundary}--\r\n".encode("utf-8"))
        body = b"".join(parts)
        headers = {
            "Content-Type": f"multipart/form-data; boundary={boundary}",
            "Accept": "application/json",
            "Connection": "keep-alive",
        }
        assert self._conn is not None
        t0 = time.monotonic()
        try:
            self._conn.request("POST", "/inference", body=body, headers=headers)
            resp = self._conn.getresponse()
            raw = resp.read()
        except (ConnectionError, http.client.HTTPException, OSError):
            self._conn.close()
            self._conn = http.client.HTTPConnection("127.0.0.1", self._port, timeout=self._timeout)
            self._conn.request("POST", "/inference", body=body, headers=headers)
            resp = self._conn.getresponse()
            raw = resp.read()
        latency = round(time.monotonic() - t0, 3)
        if resp.status >= 400:
            raise RuntimeError(f"/inference HTTP {resp.status}: {raw.decode('utf-8', 'replace')}")
        doc = json.loads(raw.decode("utf-8"))
        raw_text = str(doc.get("text", "")).strip()
        if isinstance(doc.get("duration"), (int, float)):
            dur = float(doc["duration"])
        guarded, truncated = guard_transcript(raw_text, duration_sec=dur)
        return guarded, latency, float(dur or 0.0), truncated


def _clip_epoch_utc(
    row: dict[str, str],
    *,
    default_start_epoch: float | None = None,
) -> float | None:
    rdate = (row.get("recording_date") or "").strip()
    ut = (row.get("utc_time") or "").strip().rstrip("Z")
    base: float | None = None
    if rdate and rdate.upper() != "UNKNOWN" and len(ut) >= 4 and ut[:4].isdigit():
        try:
            base = (
                datetime.fromisoformat(f"{rdate}T{ut[:2]}:{ut[2:4]}:00+00:00")
                .astimezone(timezone.utc)
                .timestamp()
            )
        except ValueError:
            base = None
    if base is None:
        base = default_start_epoch
    if base is None:
        return None
    return base + float(row.get("start_ms") or 0.0) / 1000.0


def _build_postprocess_pipeline(post_format: str):
    if post_format == "training":
        return pp.default_pipeline(disabled=DEFAULT_TRAINING_DISABLED_PLUGINS), "display"
    if post_format == "display":
        return pp.default_pipeline(), "display"
    if post_format == "eval":
        return pp.default_pipeline(
            stages=(pp.Stage.CLEAN, pp.Stage.LEXICAL, pp.Stage.NUMBERS, pp.Stage.DOMAIN)
        ), "eval"
    return None, "none"


def run_crispasr_draft_transcription(
    manifest: Path,
    *,
    model: str | Path | None = None,
    out: Path | None = None,
    airport: list[str] | None = None,
    facility: list[str] | None = None,
    start_sec: float | None = None,
    end_sec: float | None = None,
    clip_id: list[str] | None = None,
    limit: int | None = None,
    sample_evenly: bool = False,
    resume: bool = False,
    beam_size: int = 1,
    transcript_mode: str | None = None,
    config_dir: Path | None = None,
    hotwords: str | None = None,
    hotwords_files: Sequence[Path] | None = None,
    hotword_radius_nm: float = DEFAULT_HOTWORD_RADIUS_NM,
    hotwords_boost: float = DEFAULT_HOTWORD_BOOST,
    use_hotwords: bool = True,
    default_airport: str | None = None,
    default_utc_start: str | None = None,
    adsb_files: Sequence[Path] = (),
    post_format: str = "training",
    client_factory: type[CrispAsrServerClient] | Any = CrispAsrServerClient,
) -> Path:
    """Transcribe manifest clips using latest CrispASR model + E2E hotwords & PP."""
    if not manifest.exists():
        raise FileNotFoundError(f"Manifest not found: {manifest}")

    with open(manifest, newline="", encoding="utf-8") as f:
        rows = list(csv.DictReader(f))

    if airport:
        targets = {a.upper() for a in airport}
        rows = [r for r in rows if r["airport"].upper() in targets]
    if facility:
        facs = {fac.lower() for fac in facility}
        rows = [r for r in rows if r["facility"].lower() in facs]
    if start_sec is not None:
        start_ms = int(round(start_sec * 1000.0))
        rows = [r for r in rows if int(r["end_ms"]) >= start_ms]
    if end_sec is not None:
        end_ms = int(round(end_sec * 1000.0))
        rows = [r for r in rows if int(r["start_ms"]) <= end_ms]
    if clip_id:
        cids = set(clip_id)
        rows = [r for r in rows if r["clip_id"] in cids]

    if not rows:
        raise ValueError("No manifest rows match the specified --airport / --facility filters.")

    if limit is not None:
        rows = select_evenly_across_sources(rows, limit) if sample_evenly else rows[:limit]

    model_path, model_id, default_tmode = resolve_latest_released_model(model)
    eff_tmode = transcript_mode or default_tmode

    staging_root = manifest.parent
    out_csv = out or (staging_root / "drafts" / f"{model_id}.csv")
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

    resolver = TrainingHotwordResolver(config_dir)
    explicit_phrases: list[str] = []
    if hotwords:
        explicit_phrases.extend(h.strip() for h in hotwords.split(",") if h.strip())
    if hotwords_files:
        for hp in hotwords_files:
            explicit_phrases.extend(_parse_hotword_file(Path(hp)))
    explicit_hw = _dedup(explicit_phrases)

    default_start_epoch: float | None = None
    if default_utc_start:
        from training.adsb import parse_utc_timestamp

        default_start_epoch = parse_utc_timestamp(default_utc_start)

    adsb_index = TrainingAdsbIndex(adsb_files)
    pipe, pp_mode = _build_postprocess_pipeline(post_format)

    # Group by recording session and sort chronologically so session callsign memory
    # accumulates across consecutive utterances without cross-session bleeding.
    sessions: dict[tuple[str, str], list[dict[str, str]]] = defaultdict(list)
    for r in rows:
        raw_ap = (r.get("airport") or "").strip().upper()
        eff_ap = raw_ap if raw_ap and raw_ap != "UNKNOWN" else (default_airport or "").strip().upper()
        rec_date = (r.get("recording_date") or "").strip()
        sess_key = (
            (eff_ap or "UNKNOWN", rec_date)
            if rec_date and rec_date != "UNKNOWN"
            else (eff_ap or "UNKNOWN", r["source_file"])
        )
        sessions[sess_key].append(r)

    ordered_sessions: list[tuple[tuple[str, str], list[dict[str, str]]]] = []
    for skey, srows in sessions.items():
        ordered_sessions.append(
            (skey, sorted(srows, key=lambda r: (r.get("utc_time") or "", int(float(r.get("start_ms") or 0)))))
        )

    write_mode = "a" if (resume and out_csv.exists() and existing_rows) else "w"
    latencies: list[float] = []
    non_empty = 0

    with client_factory(
        model_path,
        transcript_mode=eff_tmode,
        beam_size=beam_size,
    ) as client, open(out_csv, write_mode, newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=DRAFT_FIELDNAMES)
        if write_mode == "w":
            writer.writeheader()

        pbar = tqdm(total=len(rows), desc=f"Transcribing (crispasr:{model_id})")
        try:
            for (eff_ap, _), srows in ordered_sessions:
                if not use_hotwords:
                    hw_ctx = TrainingHotwordContext((), hotwords_boost, None, (), (), (), ())
                elif explicit_hw:
                    base_ctx = resolver.resolve(
                        eff_ap,
                        radius_nm=hotword_radius_nm,
                        boost=hotwords_boost,
                        include_static=False,
                    )
                    hw_ctx = TrainingHotwordContext(
                        hotwords=explicit_hw,
                        boost=float(hotwords_boost),
                        active_airport=base_ctx.active_airport,
                        nearby_airports=base_ctx.nearby_airports,
                        active_runways=base_ctx.active_runways,
                        active_frequencies=base_ctx.active_frequencies,
                        active_taxiways=base_ctx.active_taxiways,
                        lat=base_ctx.lat,
                        lon=base_ctx.lon,
                    )
                else:
                    hw_ctx = resolver.resolve(
                        eff_ap,
                        radius_nm=hotword_radius_nm,
                        boost=hotwords_boost,
                    )

                sess_mem = RollingSessionMemory()
                for row in srows:
                    wav_path = Path(row["wav_path"])
                    if not wav_path.is_absolute():
                        wav_path = staging_root / wav_path

                    guarded, latency, dur, _trunc = client.transcribe_wav(
                        wav_path,
                        hotwords=hw_ctx.hotwords,
                        hotwords_boost=hw_ctx.boost if hw_ctx.hotwords else None,
                    )

                    t_ep = _clip_epoch_utc(row, default_start_epoch=default_start_epoch)
                    now_ts = t_ep if t_ep is not None else float(row.get("start_ms") or 0.0) / 1000.0
                    adsb_cs = adsb_index.active_callsigns(
                        t_center=t_ep,
                        lat=hw_ctx.lat,
                        lon=hw_ctx.lon,
                    )
                    nearby_cs = tuple(dict.fromkeys((*adsb_cs, *sess_mem.active_tails(now_ts))))

                    if pipe is None:
                        norm = normalize_transcript(guarded)
                    else:
                        ctx = pp.PostProcessContext(
                            mode=pp_mode,
                            active_airport=hw_ctx.active_airport,
                            nearby_airports=hw_ctx.nearby_airports,
                            active_runways=hw_ctx.active_runways,
                            active_frequencies=hw_ctx.active_frequencies,
                            active_taxiways=hw_ctx.active_taxiways,
                            callsign=None,
                            nearby_callsigns=nearby_cs,
                            duration_sec=dur or None,
                        )
                        norm = pipe.run(guarded, ctx)
                        sess_mem.observe(norm, now_ts)

                    if norm:
                        non_empty += 1
                    latencies.append(latency)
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
                            "backend": "crispasr",
                            "model_id": model_id,
                            "draft_transcription": guarded,
                            "normalized_transcription": norm,
                            "avg_logprob": "",
                            "no_speech_prob": "",
                            "compression_ratio": "",
                            "latency_sec": f"{latency:.3f}",
                            "audit_status": "pending",
                        }
                    )
                    f.flush()
                    pbar.update(1)
        finally:
            pbar.close()

    mean_lat = sum(latencies) / len(latencies)
    print(f"\nCompleted {len(rows)} clips ({non_empty} non-empty transcripts) with {model_id}.")
    print(f"Average latency: {mean_lat:.3f}s/clip | Output CSV: {out_csv}")
    return out_csv
