"""Historical ADS-B trace fetcher for the ATCaption training pipeline.

Streams daily ``adsblol/globe_history_<YYYY>`` releases directly from GitHub
without extracting archives to disk, filters to spacetime boxes derived from
airport coordinates / timestamps (or ``segments_manifest.csv`` / audio files),
removes high-altitude overflights and unidentified aircraft, and emits a
compact JSON cache consumed by ``atcaption-train transcribe --adsb``.

Uses only the Python standard library plus ``atcaption.airports`` and
``atcaption.metadata`` so it works identically in ``.venv`` and ``.venv-cohere``.
"""

from __future__ import annotations

import argparse
import csv
import gzip
import json
import math
import os
import shutil
import subprocess
import sys
import tarfile
import urllib.error
import urllib.request
import wave
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import IO, Any

from atcaption import airports as airports_mod
from atcaption.metadata import parse_liveatc_filename

__all__ = [
    "DEFAULT_MAX_ALT_FT",
    "DEFAULT_PAD_MIN",
    "DEFAULT_RADIUS_NM",
    "DEFAULT_SAMPLE_INTERVAL_SEC",
    "EARTH_RADIUS_NM",
    "SpacetimeBox",
    "add_fetch_adsb_arguments",
    "boxes_from_manifest",
    "boxes_from_query",
    "build_fetch_adsb_parser",
    "dates_for_window",
    "extract_traces_from_stream",
    "fetch_adsb_for_boxes",
    "haversine_nm",
    "iso_utc",
    "main",
    "merge_aircraft",
    "parse_utc_timestamp",
    "probe_audio_duration_sec",
    "release_asset_urls",
    "resolve_airport_coords",
    "run_fetch_adsb",
]

EARTH_RADIUS_NM = 3440.065
DEFAULT_RADIUS_NM = 20.0
DEFAULT_PAD_MIN = 10.0
DEFAULT_MAX_ALT_FT = 18000
DEFAULT_SAMPLE_INTERVAL_SEC = 15.0


def _find_repo_root(start: Path | None = None) -> Path:
    anchor = (start or Path(__file__)).resolve()
    for cand in (anchor, *anchor.parents):
        if (cand / "pyproject.toml").is_file() and (cand / "config").is_dir():
            return cand
    return Path.cwd()


@dataclass(frozen=True, slots=True)
class SpacetimeBox:
    """Spatiotemporal query volume for filtering historical ADS-B traces."""

    label: str
    lat: float
    lon: float
    radius_nm: float
    t_start: float
    t_end: float
    max_alt_ft: int | None = DEFAULT_MAX_ALT_FT


def haversine_nm(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Great-circle distance in nautical miles between two WGS84 coordinates."""
    p1 = math.radians(lat1)
    p2 = math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2.0) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2.0) ** 2
    return 2.0 * EARTH_RADIUS_NM * math.asin(min(1.0, math.sqrt(max(0.0, a))))


def parse_utc_timestamp(ts_str: str) -> float:
    """Parse an ISO-8601 timestamp string into UTC Unix epoch seconds.

    Accepts ``Z`` suffixes, explicit offsets (e.g. ``-08:00``), or naive strings
    (interpreted as UTC). Raises ``ValueError`` on invalid input.
    """
    raw = (ts_str or "").strip()
    if not raw:
        raise ValueError("Empty timestamp string")
    if "T" not in raw and " " not in raw:
        raise ValueError(f"Expected ISO-8601 date+time timestamp, got: {ts_str!r}")
    normalized = raw[:-1] + "+00:00" if raw.endswith(("Z", "z")) else raw
    dt = datetime.fromisoformat(normalized)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    else:
        dt = dt.astimezone(timezone.utc)
    return dt.timestamp()


def iso_utc(epoch: float) -> str:
    """Format UTC Unix epoch seconds as ``YYYY-MM-DDTHH:MM:SSZ``."""
    return datetime.fromtimestamp(float(epoch), tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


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


def resolve_airport_coords(
    ident: str,
    config_dir: Path | None = None,
) -> tuple[str, float, float]:
    """Resolve an airport identifier via ``config/airport_coords.csv``.

    Returns ``(canonical_ident, lat, lon)``; raises ``ValueError`` if missing.
    """
    base = Path(config_dir) if config_dir is not None else (_find_repo_root() / "config")
    records = airports_mod.load_airport_index(base / "airport_coords.csv")
    by_ident: dict[str, airports_mod.AirportRecord] = {}
    for rec in records:
        k = rec.ident.strip().upper()
        if k and k not in by_ident:
            by_ident[k] = rec
    for cand in _ident_candidates(ident):
        rec = by_ident.get(cand)
        if rec is not None:
            return rec.ident.strip().upper(), rec.lat, rec.lon
    raise ValueError(f"Airport identifier {ident!r} not found in {base / 'airport_coords.csv'}")


def probe_audio_duration_sec(audio_path: Path) -> float | None:
    """Return audio duration in seconds via stdlib ``wave`` or ``ffprobe``, else ``None``."""
    path = Path(audio_path)
    if path.suffix.lower() == ".wav":
        try:
            with wave.open(str(path), "rb") as wf:
                rate = wf.getframerate()
                frames = wf.getnframes()
                if rate > 0 and frames >= 0:
                    return frames / float(rate)
        except (wave.Error, EOFError, OSError):
            pass

    ffprobe = shutil.which("ffprobe")
    if ffprobe:
        try:
            res = subprocess.run(
                [
                    ffprobe,
                    "-v",
                    "error",
                    "-show_entries",
                    "format=duration",
                    "-of",
                    "default=noprint_wrappers=1:nokey=1",
                    str(path),
                ],
                capture_output=True,
                text=True,
                timeout=15.0,
                check=False,
            )
            if res.returncode == 0 and res.stdout.strip():
                val = float(res.stdout.strip())
                if math.isfinite(val) and val > 0:
                    return val
        except (OSError, ValueError, subprocess.SubprocessError):
            pass
    return None


def dates_for_window(t_start: float, t_end: float) -> list[str]:
    """Return sorted ``YYYY-MM-DD`` UTC calendar dates overlapped by ``[t_start, t_end]``."""
    if t_end < t_start:
        raise ValueError(f"t_end ({t_end}) precedes t_start ({t_start})")
    d0 = datetime.fromtimestamp(t_start, tz=timezone.utc).date()
    d1 = datetime.fromtimestamp(t_end, tz=timezone.utc).date()
    out: list[str] = []
    cur = d0
    while cur <= d1:
        out.append(cur.strftime("%Y-%m-%d"))
        cur += timedelta(days=1)
    return out


def release_asset_urls(
    date_str: str,
    *,
    tag: str | None = None,
    repo: str | None = None,
) -> tuple[str, list[str]]:
    """Query GitHub release metadata for ``adsblol/globe_history_<YYYY>``.

    Returns ``(resolved_tag, sorted_tar_asset_urls)``.
    """
    parts = date_str.strip().split("-")
    if len(parts) != 3 or not all(p.isdigit() for p in parts):
        raise ValueError(f"Expected YYYY-MM-DD date string, got: {date_str!r}")
    year, month, day = parts
    eff_repo = repo or f"adsblol/globe_history_{year}"
    eff_tag = tag or f"v{year}.{month}.{day}-planes-readsb-prod-0"
    api_url = f"https://api.github.com/repos/{eff_repo}/releases/tags/{eff_tag}"

    headers = {"User-Agent": "atcaption-adsb-fetch"}
    token = os.environ.get("GITHUB_TOKEN", "").strip()
    if token:
        headers["Authorization"] = f"Bearer {token}"

    req = urllib.request.Request(api_url, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            data = json.load(resp)
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            raise RuntimeError(
                f"GitHub release tag {eff_tag!r} was not found in {eff_repo}. "
                "adsblol publishes daily archives after UTC midnight; pass --tag to override."
            ) from exc
        raise RuntimeError(f"GitHub API HTTP {exc.code} querying {api_url}: {exc.reason}") from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(f"Failed to query GitHub API ({api_url}): {exc.reason}") from exc

    assets = sorted(
        (a for a in data.get("assets", []) if ".tar" in a.get("name", "")),
        key=lambda a: a["name"],
    )
    if not assets:
        raise RuntimeError(f"No .tar assets found in release {eff_repo}@{eff_tag}")
    return eff_tag, [a["browser_download_url"] for a in assets]


def _parse_manifest_row_window(
    row: dict[str, str],
    *,
    default_start_epoch: float | None,
) -> tuple[float, float] | None:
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
    start_sec = float(row.get("start_ms") or 0.0) / 1000.0
    end_sec = float(row.get("end_ms") or row.get("start_ms") or 0.0) / 1000.0
    clip_start = base + start_sec
    clip_end = max(clip_start, base + end_sec)
    return clip_start, clip_end


def boxes_from_manifest(
    manifest: Path,
    *,
    config_dir: Path | None = None,
    airports: Sequence[str] | None = None,
    default_airport: str | None = None,
    default_utc_start: str | None = None,
    radius_nm: float = DEFAULT_RADIUS_NM,
    pad_min: float = DEFAULT_PAD_MIN,
    max_alt_ft: int | None = DEFAULT_MAX_ALT_FT,
) -> tuple[list[SpacetimeBox], list[str]]:
    """Derive grouped ``SpacetimeBox`` queries from a ``segments_manifest.csv``.

    Returns ``(boxes, warnings)``; clips missing airport or UTC timestamp are skipped
    with an actionable warning naming the source file and fallback CLI flags.
    """
    mpath = Path(manifest)
    if not mpath.is_file():
        raise FileNotFoundError(f"Manifest not found: {mpath}")

    default_start_epoch = parse_utc_timestamp(default_utc_start) if default_utc_start else None
    ap_filter = {a.strip().upper() for a in airports if a and a.strip()} if airports else None
    eff_max_alt = max_alt_ft if (max_alt_ft is not None and max_alt_ft > 0) else None
    pad_sec = max(0.0, float(pad_min)) * 60.0

    with open(mpath, newline="", encoding="utf-8") as f:
        rows = list(csv.DictReader(f))

    coord_cache: dict[str, tuple[str, float, float]] = {}
    groups: dict[tuple[str, str], list[tuple[float, float, float, float]]] = defaultdict(list)
    skipped_reasons: dict[str, set[str]] = defaultdict(set)

    for row in rows:
        src = (row.get("source_file") or row.get("clip_id") or "<unknown>").strip()
        raw_ap = (row.get("airport") or "").strip().upper()
        eff_ap = raw_ap if raw_ap and raw_ap != "UNKNOWN" else (default_airport or "").strip().upper()
        if not eff_ap or eff_ap == "UNKNOWN":
            skipped_reasons[src].add("missing airport (pass --default-airport)")
            continue
        if ap_filter is not None and eff_ap not in ap_filter and raw_ap not in ap_filter:
            continue

        window = _parse_manifest_row_window(row, default_start_epoch=default_start_epoch)
        if window is None:
            skipped_reasons[src].add("missing UTC timestamp (pass --default-utc-start)")
            continue

        if eff_ap not in coord_cache:
            coord_cache[eff_ap] = resolve_airport_coords(eff_ap, config_dir=config_dir)
        canon_ap, lat, lon = coord_cache[eff_ap]
        clip_start, clip_end = window
        utc_day = datetime.fromtimestamp(clip_start, tz=timezone.utc).strftime("%Y-%m-%d")
        groups[(canon_ap, utc_day)].append((clip_start, clip_end, lat, lon))

    warnings = [
        f"Skipped source_file {src!r}: {', '.join(sorted(reasons))}"
        for src, reasons in sorted(skipped_reasons.items())
    ]

    boxes: list[SpacetimeBox] = []
    for (canon_ap, utc_day), spans in sorted(groups.items()):
        t_min = min(s[0] for s in spans) - pad_sec
        t_max = max(s[1] for s in spans) + pad_sec
        lat, lon = spans[0][2], spans[0][3]
        boxes.append(
            SpacetimeBox(
                label=f"{canon_ap}@{utc_day}",
                lat=lat,
                lon=lon,
                radius_nm=float(radius_nm),
                t_start=t_min,
                t_end=t_max,
                max_alt_ft=eff_max_alt,
            )
        )

    if not boxes:
        hint = f" ({'; '.join(warnings)})" if warnings else ""
        raise ValueError(f"No valid airport/timestamp spacetime boxes resolved from {mpath}{hint}")
    return boxes, warnings


def boxes_from_query(
    *,
    airports: Sequence[str] | None = None,
    lat: float | None = None,
    lon: float | None = None,
    audio: Path | None = None,
    utc_start: str | None = None,
    utc_end: str | None = None,
    duration_min: float | None = None,
    radius_nm: float = DEFAULT_RADIUS_NM,
    pad_min: float = DEFAULT_PAD_MIN,
    max_alt_ft: int | None = DEFAULT_MAX_ALT_FT,
    config_dir: Path | None = None,
) -> list[SpacetimeBox]:
    """Build ``SpacetimeBox`` query object(s) from CLI arguments or an audio file."""
    ap_list = [a.strip().upper() for a in (airports or ()) if a and a.strip()]
    if (lat is None) != (lon is None):
        raise ValueError("Both --lat and --lon must be provided together.")
    if lat is not None and ap_list:
        raise ValueError("Specify either --airport or --lat/--lon, not both.")

    inferred_ap: str | None = None
    inferred_start: str | None = None
    probed_dur: float | None = None
    if audio is not None:
        audio_path = Path(audio)
        if not audio_path.is_file():
            raise FileNotFoundError(f"Audio file not found: {audio_path}")
        meta = parse_liveatc_filename(audio_path)
        if meta.airport != "UNKNOWN":
            inferred_ap = meta.airport
        if meta.recording_date != "UNKNOWN" and meta.utc_time != "UNKNOWN":
            ut = meta.utc_time.rstrip("Z")
            if len(ut) >= 4 and ut[:4].isdigit():
                inferred_start = f"{meta.recording_date}T{ut[:2]}:{ut[2:4]}:00Z"
        if utc_end is None and duration_min is None:
            probed_dur = probe_audio_duration_sec(audio_path)

    eff_utc_start = utc_start or inferred_start
    if not eff_utc_start:
        raise ValueError(
            "Start time is required (--utc-start YYYY-MM-DDTHH:MM:SSZ, or a LiveATC-named --audio file)."
        )
    t_start = parse_utc_timestamp(eff_utc_start)

    if utc_end is not None:
        t_end = parse_utc_timestamp(utc_end)
    elif duration_min is not None:
        t_end = t_start + float(duration_min) * 60.0
    elif probed_dur is not None:
        t_end = t_start + probed_dur
    else:
        t_end = t_start + 3600.0

    if t_end < t_start:
        raise ValueError(f"utc_end ({iso_utc(t_end)}) precedes utc_start ({iso_utc(t_start)})")

    pad_sec = max(0.0, float(pad_min)) * 60.0
    win_start = t_start - pad_sec
    win_end = t_end + pad_sec
    eff_max_alt = max_alt_ft if (max_alt_ft is not None and max_alt_ft > 0) else None

    if lat is not None and lon is not None:
        return [
            SpacetimeBox(
                label=f"({lat:.4f},{lon:.4f})",
                lat=float(lat),
                lon=float(lon),
                radius_nm=float(radius_nm),
                t_start=win_start,
                t_end=win_end,
                max_alt_ft=eff_max_alt,
            )
        ]

    if not ap_list and inferred_ap:
        ap_list = [inferred_ap]
    if not ap_list:
        raise ValueError(
            "Location is required (--airport CODE, --lat/--lon, or a LiveATC-named --audio file)."
        )

    boxes: list[SpacetimeBox] = []
    for ap in ap_list:
        canon_ap, ap_lat, ap_lon = resolve_airport_coords(ap, config_dir=config_dir)
        boxes.append(
            SpacetimeBox(
                label=canon_ap,
                lat=ap_lat,
                lon=ap_lon,
                radius_nm=float(radius_nm),
                t_start=win_start,
                t_end=win_end,
                max_alt_ft=eff_max_alt,
            )
        )
    return boxes


def _alt_value_and_ft(raw_alt: Any) -> tuple[int | str | None, int | None]:
    if raw_alt == "ground":
        return "ground", 0
    if isinstance(raw_alt, (int, float)):
        val = int(round(raw_alt))
        return val, val
    return None, None


def extract_traces_from_stream(
    stream: IO[bytes],
    boxes: Sequence[SpacetimeBox],
    *,
    sample_interval_sec: float = DEFAULT_SAMPLE_INTERVAL_SEC,
    label: str = "",
    progress_every: int = 40000,
) -> tuple[list[dict[str, Any]], int, int]:
    """Stream a ``tar`` stream once and extract filtered aircraft for ``boxes``.

    Returns ``(aircraft_list, trace_files_scanned, parse_errors)``.
    """
    if not boxes:
        return [], 0, 0

    global_t_min = min(b.t_start for b in boxes)
    global_t_max = max(b.t_end for b in boxes)
    prepared = []
    for b in boxes:
        lat_pad = b.radius_nm / 60.0 + 0.05
        lon_pad = b.radius_nm / (60.0 * max(0.2, math.cos(math.radians(b.lat)))) + 0.05
        prepared.append(
            {
                "box": b,
                "lat_min": b.lat - lat_pad,
                "lat_max": b.lat + lat_pad,
                "lon_min": b.lon - lon_pad,
                "lon_max": b.lon + lon_pad,
            }
        )

    matched: list[dict[str, Any]] = []
    trace_files = 0
    errors = 0
    prefix = f"[{label}] " if label else ""

    with tarfile.open(fileobj=stream, mode="r|") as tf:
        for member in tf:
            if not member.isfile():
                continue
            name = member.name
            if (
                "/traces/" not in name
                and not name.startswith("traces/")
                and not name.startswith("./traces/")
            ) or not name.endswith(".json"):
                continue

            trace_files += 1
            if progress_every > 0 and trace_files % progress_every == 0:
                print(
                    f"{prefix}scanned {trace_files} trace files, matched {len(matched)}...",
                    flush=True,
                )

            f = tf.extractfile(member)
            if f is None:
                continue
            raw = f.read()
            if raw[:2] == b"\x1f\x8b":
                try:
                    raw = gzip.decompress(raw)
                except OSError:
                    errors += 1
                    continue
            try:
                obj = json.loads(raw)
            except (json.JSONDecodeError, UnicodeDecodeError):
                errors += 1
                continue

            base_ts = obj.get("timestamp")
            pts = obj.get("trace")
            if not isinstance(base_ts, (int, float)) or not isinstance(pts, list) or not pts:
                continue

            dt0 = pts[0][0] if isinstance(pts[0], list) and pts[0] and isinstance(pts[0][0], (int, float)) else 0.0
            dt1 = pts[-1][0] if isinstance(pts[-1], list) and pts[-1] and isinstance(pts[-1][0], (int, float)) else 0.0
            if (float(base_ts) + float(dt1)) < global_t_min or (float(base_ts) + float(dt0)) > global_t_max:
                continue

            top_flight = obj.get("flight")
            base_flights = [top_flight.strip().upper()] if isinstance(top_flight, str) and top_flight.strip() else []
            icao = (obj.get("icao") or "").strip().upper()
            reg = (obj.get("r") or "").strip().upper()
            ac_type = (obj.get("t") or "").strip().upper()
            desc = (obj.get("desc") or "").strip()

            flights_set: set[str] = set(base_flights)
            sampled: list[list[Any]] = []
            min_dist = float("inf")
            min_alt: int | None = None
            first_in: float | None = None
            last_in: float | None = None
            last_sampled_t = -1e18

            for pt in pts:
                if not isinstance(pt, list) or len(pt) < 4:
                    continue
                dt, plat, plon, raw_alt = pt[0], pt[1], pt[2], pt[3]
                if not isinstance(dt, (int, float)) or not isinstance(plat, (int, float)) or not isinstance(plon, (int, float)):
                    continue
                t_epoch = float(base_ts) + float(dt)
                if t_epoch < global_t_min or t_epoch > global_t_max:
                    continue

                alt_val, alt_ft = _alt_value_and_ft(raw_alt)
                best_hit_dist: float | None = None
                for entry in prepared:
                    b = entry["box"]
                    if t_epoch < b.t_start or t_epoch > b.t_end:
                        continue
                    if b.max_alt_ft is not None and alt_ft is not None and alt_ft > b.max_alt_ft:
                        continue
                    if not (entry["lat_min"] <= plat <= entry["lat_max"] and entry["lon_min"] <= plon <= entry["lon_max"]):
                        continue
                    dist = haversine_nm(b.lat, b.lon, float(plat), float(plon))
                    if dist <= b.radius_nm and (best_hit_dist is None or dist < best_hit_dist):
                        best_hit_dist = dist

                if best_hit_dist is None:
                    continue

                if len(pt) > 8 and isinstance(pt[8], dict):
                    fl = pt[8].get("flight")
                    if isinstance(fl, str) and fl.strip():
                        flights_set.add(fl.strip().upper())

                if best_hit_dist < min_dist:
                    min_dist = best_hit_dist
                if alt_ft is not None and (min_alt is None or alt_ft < min_alt):
                    min_alt = alt_ft
                if first_in is None or t_epoch < first_in:
                    first_in = t_epoch
                if last_in is None or t_epoch > last_in:
                    last_in = t_epoch

                if not sampled or (t_epoch - last_sampled_t) >= sample_interval_sec:
                    sampled.append(
                        [
                            round(t_epoch, 1),
                            round(float(plat), 4),
                            round(float(plon), 4),
                            alt_val,
                            round(best_hit_dist, 2),
                        ]
                    )
                    last_sampled_t = t_epoch

            if not sampled:
                continue
            # TrainingAdsbIndex uses flights + reg only; skip anonymous ADS-B tracks.
            if not flights_set and not reg:
                continue

            matched.append(
                {
                    "icao": icao,
                    "reg": reg,
                    "type": ac_type,
                    "desc": desc,
                    "flights": sorted(flights_set),
                    "min_dist_nm": round(min_dist, 2),
                    "min_alt_ft": min_alt,
                    "first_utc": iso_utc(first_in if first_in is not None else sampled[0][0]),
                    "last_utc": iso_utc(last_in if last_in is not None else sampled[-1][0]),
                    "points": sampled,
                }
            )

    return matched, trace_files, errors


def merge_aircraft(records: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    """Deduplicate and merge aircraft trace records across multiple tar scans."""
    merged: dict[tuple[str, str], dict[str, Any]] = {}
    unique_idx = 0
    for rec in records:
        icao = str(rec.get("icao") or "").strip().upper()
        reg = str(rec.get("reg") or "").strip().upper()
        if icao or reg:
            key = (icao, reg)
        else:
            key = ("", f"__anon_{unique_idx}")
            unique_idx += 1

        existing = merged.get(key)
        if existing is None:
            merged[key] = {
                "icao": icao,
                "reg": reg,
                "type": str(rec.get("type") or "").strip().upper(),
                "desc": str(rec.get("desc") or "").strip(),
                "flights": sorted({str(f).strip().upper() for f in (rec.get("flights") or ()) if str(f).strip()}),
                "min_dist_nm": float(rec.get("min_dist_nm", float("inf"))),
                "min_alt_ft": rec.get("min_alt_ft"),
                "first_utc": rec.get("first_utc"),
                "last_utc": rec.get("last_utc"),
                "points": list(rec.get("points") or ()),
            }
            continue

        flights = set(existing["flights"])
        flights.update(str(f).strip().upper() for f in (rec.get("flights") or ()) if str(f).strip())
        existing["flights"] = sorted(flights)
        if not existing["type"] and rec.get("type"):
            existing["type"] = str(rec["type"]).strip().upper()
        if not existing["desc"] and rec.get("desc"):
            existing["desc"] = str(rec["desc"]).strip()
        if isinstance(rec.get("min_dist_nm"), (int, float)):
            existing["min_dist_nm"] = round(min(existing["min_dist_nm"], float(rec["min_dist_nm"])), 2)
        alt = rec.get("min_alt_ft")
        if isinstance(alt, int):
            cur_alt = existing["min_alt_ft"]
            existing["min_alt_ft"] = alt if cur_alt is None else min(cur_alt, alt)
        if rec.get("first_utc") and (not existing["first_utc"] or rec["first_utc"] < existing["first_utc"]):
            existing["first_utc"] = rec["first_utc"]
        if rec.get("last_utc") and (not existing["last_utc"] or rec["last_utc"] > existing["last_utc"]):
            existing["last_utc"] = rec["last_utc"]

        seen_pts = {tuple(p) for p in existing["points"]}
        for pt in rec.get("points") or ():
            tpt = tuple(pt)
            if tpt not in seen_pts:
                seen_pts.add(tpt)
                existing["points"].append(list(pt))
        existing["points"].sort(key=lambda p: p[0])

    out = list(merged.values())
    out.sort(key=lambda a: (a.get("min_dist_nm", 9999.0), a.get("first_utc") or "", a.get("icao") or ""))
    return out


def fetch_adsb_for_boxes(
    boxes: Sequence[SpacetimeBox],
    *,
    out_path: Path,
    tag: str | None = None,
    repo: str | None = None,
    sample_interval_sec: float = DEFAULT_SAMPLE_INTERVAL_SEC,
    pretty: bool = False,
) -> Path:
    """Stream required daily ``adsblol`` archives and write filtered JSON cache."""
    if not boxes:
        raise ValueError("At least one SpacetimeBox is required.")
    curl_bin = shutil.which("curl")
    if not curl_bin:
        raise RuntimeError("`curl` is required on PATH to stream adsblol release archives.")

    boxes_by_date: dict[str, list[SpacetimeBox]] = defaultdict(list)
    for b in boxes:
        for d in dates_for_window(b.t_start, b.t_end):
            boxes_by_date[d].append(b)

    if tag is not None and len(boxes_by_date) > 1:
        raise ValueError("--tag overrides a single archive tag and cannot span multiple UTC dates.")

    all_aircraft: list[dict[str, Any]] = []
    tags_used: list[str] = []
    total_scanned = 0
    total_errors = 0

    for date_str in sorted(boxes_by_date):
        day_boxes = boxes_by_date[date_str]
        resolved_tag, urls = release_asset_urls(date_str, tag=tag, repo=repo)
        tags_used.append(resolved_tag)
        print(
            f"[{resolved_tag}] streaming {len(urls)} tar part(s) across {len(day_boxes)} query box(es)...",
            flush=True,
        )
        proc = subprocess.Popen(
            [curl_bin, "-sSL", "-f", *urls],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        assert proc.stdout is not None
        try:
            acs, scanned, errs = extract_traces_from_stream(
                proc.stdout,
                day_boxes,
                sample_interval_sec=sample_interval_sec,
                label=resolved_tag,
            )
        finally:
            proc.stdout.close()
            stderr_bytes = proc.stderr.read() if proc.stderr else b""
            rc = proc.wait()
            if rc != 0:
                err_txt = stderr_bytes.decode("utf-8", "replace").strip()
                raise RuntimeError(f"curl exited with code {rc} for {resolved_tag}: {err_txt}")
        all_aircraft.extend(acs)
        total_scanned += scanned
        total_errors += errs

    deduped = merge_aircraft(all_aircraft)
    payload = {
        "source": "adsblol/globe_history",
        "tags": tags_used,
        "queries": [
            {
                "label": b.label,
                "lat": round(b.lat, 6),
                "lon": round(b.lon, 6),
                "radius_nm": b.radius_nm,
                "utc_start": iso_utc(b.t_start),
                "utc_end": iso_utc(b.t_end),
                "max_alt_ft": b.max_alt_ft,
            }
            for b in boxes
        ],
        "trace_files_scanned": total_scanned,
        "parse_errors": total_errors,
        "matched_count": len(deduped),
        "aircraft": deduped,
    }
    out = Path(out_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    if pretty:
        text = json.dumps(payload, indent=2)
    else:
        text = json.dumps(payload, separators=(",", ":"))
    out.write_text(text, encoding="utf-8")
    print(
        f"Wrote {out} ({len(deduped)} aircraft from {total_scanned} scanned traces, "
        f"parse_errors={total_errors}).",
        flush=True,
    )
    return out


def add_fetch_adsb_arguments(parser: argparse.ArgumentParser) -> argparse.ArgumentParser:
    """Attach CLI arguments for ``atcaption-train fetch-adsb`` and ``fetch_adsb.py``."""
    parser.add_argument(
        "--manifest",
        type=Path,
        default=None,
        help="Derive airport + UTC window queries automatically from segments_manifest.csv",
    )
    parser.add_argument(
        "--airport",
        action="append",
        default=None,
        help="Airport code (repeatable; resolves lat/lon from config/airport_coords.csv)",
    )
    parser.add_argument("--lat", type=float, default=None, help="Center latitude (requires --lon)")
    parser.add_argument("--lon", type=float, default=None, help="Center longitude (requires --lat)")
    parser.add_argument(
        "--audio",
        type=Path,
        default=None,
        help="Audio file to infer LiveATC airport/UTC start and/or duration",
    )
    parser.add_argument(
        "--utc-start",
        type=str,
        default=None,
        help="Window start (ISO-8601 UTC or offset, e.g. 2026-12-11T18:30:00Z)",
    )
    parser.add_argument(
        "--utc-end",
        type=str,
        default=None,
        help="Window end (ISO-8601); overrides --duration-min and audio duration",
    )
    parser.add_argument(
        "--duration-min",
        type=float,
        default=None,
        help="Window duration in minutes when --utc-end is omitted (default: audio duration or 60 min)",
    )
    parser.add_argument(
        "--default-airport",
        type=str,
        default=None,
        help="Fallback airport code for manifest rows with airport=UNKNOWN",
    )
    parser.add_argument(
        "--default-utc-start",
        type=str,
        default=None,
        help="Fallback ISO-8601 recording start UTC for cockpit manifest rows with UNKNOWN date/time",
    )
    parser.add_argument(
        "--radius-nm",
        type=float,
        default=DEFAULT_RADIUS_NM,
        help=f"Radius in nautical miles around each airport/point (default: {DEFAULT_RADIUS_NM:g})",
    )
    parser.add_argument(
        "--pad-min",
        type=float,
        default=DEFAULT_PAD_MIN,
        help=f"Minutes to pad before/after each window (default: {DEFAULT_PAD_MIN:g})",
    )
    parser.add_argument(
        "--max-alt-ft",
        type=int,
        default=DEFAULT_MAX_ALT_FT,
        help=f"Drop targets above this altitude in ft MSL; 0 disables (default: {DEFAULT_MAX_ALT_FT})",
    )
    parser.add_argument(
        "--sample-interval-sec",
        type=float,
        default=DEFAULT_SAMPLE_INTERVAL_SEC,
        help=f"Downsample interval between kept track points (default: {DEFAULT_SAMPLE_INTERVAL_SEC:g})",
    )
    parser.add_argument(
        "--config-dir",
        type=Path,
        default=Path("config"),
        help="Config directory containing airport_coords.csv (default: config)",
    )
    parser.add_argument(
        "--tag",
        type=str,
        default=None,
        help="Explicit adsblol release tag override (single-day queries only)",
    )
    parser.add_argument(
        "--repo",
        type=str,
        default=None,
        help="Override GitHub repo (default: adsblol/globe_history_<YYYY>)",
    )
    parser.add_argument(
        "--out",
        type=Path,
        default=None,
        help="Output ADS-B JSON cache path (default: <manifest parent>/adsb_traces.json or training/staging/adsb_traces.json)",
    )
    parser.add_argument(
        "--pretty",
        action="store_true",
        help="Pretty-print JSON output instead of compact encoding",
    )
    return parser


def build_fetch_adsb_parser() -> argparse.ArgumentParser:
    """Create standalone ArgumentParser for ``training/scripts/fetch_adsb.py``."""
    parser = argparse.ArgumentParser(
        prog="fetch_adsb.py",
        description="Fetch and filter historical ADS-B traffic from adsblol/globe_history for training.",
    )
    return add_fetch_adsb_arguments(parser)


def run_fetch_adsb(args: argparse.Namespace) -> Path:
    """Execute historical ADS-B fetch from parsed CLI args."""
    max_alt = args.max_alt_ft if args.max_alt_ft and args.max_alt_ft > 0 else None
    if args.manifest is not None:
        boxes, warnings = boxes_from_manifest(
            args.manifest,
            config_dir=args.config_dir,
            airports=args.airport,
            default_airport=args.default_airport,
            default_utc_start=args.default_utc_start,
            radius_nm=args.radius_nm,
            pad_min=args.pad_min,
            max_alt_ft=max_alt,
        )
        for w in warnings:
            print(f"WARNING: {w}", file=sys.stderr)
        default_out = Path(args.manifest).parent / "adsb_traces.json"
    else:
        boxes = boxes_from_query(
            airports=args.airport,
            lat=args.lat,
            lon=args.lon,
            audio=args.audio,
            utc_start=args.utc_start,
            utc_end=args.utc_end,
            duration_min=args.duration_min,
            radius_nm=args.radius_nm,
            pad_min=args.pad_min,
            max_alt_ft=max_alt,
            config_dir=args.config_dir,
        )
        default_out = Path("training/staging/adsb_traces.json")

    out_path = args.out or default_out
    return fetch_adsb_for_boxes(
        boxes,
        out_path=out_path,
        tag=args.tag,
        repo=args.repo,
        sample_interval_sec=args.sample_interval_sec,
        pretty=args.pretty,
    )


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_fetch_adsb_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    run_fetch_adsb(args)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
