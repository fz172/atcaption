"""Build the airport coordinate index used for location-aware hotwords.

Downloads the public-domain OurAirports dataset (https://ourairports.com/data/,
"All data is released to the Public Domain"), filters to active US airports,
derives the radio-spoken name (drops Airport/Airfield/International Airport/
Municipal Airport/Airpark/... suffixes), and writes the index CSV consumed by
``frontend/tools/find_airports.py``.

Usage (from the repo root):

    .venv/bin/python frontend/tools/build_airport_index.py
    .venv/bin/python frontend/tools/build_airport_index.py --extra config/airport_overrides.csv

``--extra`` appends user-maintained rows (same CSV columns as the output, e.g.
private strips missing from OurAirports); their spoken_name is derived the same
way unless the row already provides one.
"""

from __future__ import annotations

import argparse
import base64
import csv
import io
import json
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

from atcaption.airports import derive_spoken_name

OURAIRPORTS_URL = "https://davidmegginson.github.io/ourairports-data/airports.csv"
OURAIRPORTS_RUNWAYS_URL = "https://davidmegginson.github.io/ourairports-data/runways.csv"
OURAIRPORTS_FREQUENCIES_URL = "https://davidmegginson.github.io/ourairports-data/airport-frequencies.csv"
FAA_AM_TAXIWAY_URL = "https://services6.arcgis.com/ssFJjBXIUyZDrSYZ/ArcGIS/rest/services/AM_Taxiway/FeatureServer/0/query"
FAA_PENDING_TAXIWAY_URL = "https://services6.arcgis.com/ssFJjBXIUyZDrSYZ/ArcGIS/rest/services/Pending_AM_Taxiway/FeatureServer/0/query"
XPLANE_GATEWAY_URL = "https://gateway.x-plane.com/apiv1"
DEFAULT_OUT = Path("config/airport_coords.csv")
DEFAULT_RUNWAYS_OUT = Path("config/airport_runways.csv")
DEFAULT_FREQUENCIES_OUT = Path("config/airport_frequencies.csv")
DEFAULT_TAXIWAYS_OUT = Path("config/airport_taxiways.csv")
FIELDS = ["ident", "name", "spoken_name", "type", "municipality", "lat", "lon"]

_TAXIWAY_TOKEN_RE = re.compile(r"^(?:[A-Z]\d{0,2}|[A-Z]{2}\d?)$")
_TAXIWAY_STOP_TOKENS = frozenset({
    "UNK", "RWY", "TWY", "GA", "RW", "TW", "AP",
    "NS", "EW", "NE", "NW", "SE", "SW", "IN", "TO", "AT", "NO", "OR", "ON", "OF",
})
_TAXIWAY_SORT_RE = re.compile(r"^([A-Z]+)(\d*)$")


def _download_file(url: str, dst: Path, min_bytes: int = 100_000) -> Path:
    dst.parent.mkdir(parents=True, exist_ok=True)
    if dst.exists() and dst.stat().st_size > min_bytes:
        print(f"Using cached source: {dst}")
        return dst
    print(f"Downloading {url} ...")
    urllib.request.urlretrieve(url, dst)
    print(f"Saved {dst} ({dst.stat().st_size / 1e6:.1f} MB)")
    return dst


def download_source(cache: Path) -> Path:
    """Download (or reuse cached) OurAirports airports.csv."""
    return _download_file(OURAIRPORTS_URL, cache / "ourairports_airports.csv", min_bytes=1_000_000)


def download_runways_source(cache: Path) -> Path:
    """Download (or reuse cached) OurAirports runways.csv."""
    return _download_file(OURAIRPORTS_RUNWAYS_URL, cache / "ourairports_runways.csv", min_bytes=500_000)


def download_frequencies_source(cache: Path) -> Path:
    """Download (or reuse cached) OurAirports airport-frequencies.csv."""
    return _download_file(
        OURAIRPORTS_FREQUENCIES_URL, cache / "ourairports_frequencies.csv", min_bytes=100_000
    )


def _clean_taxiway_token(raw: str) -> str | None:
    tok = raw.strip().upper()
    if not tok or "_" in tok or "/" in tok or tok in _TAXIWAY_STOP_TOKENS:
        return None
    if not _TAXIWAY_TOKEN_RE.match(tok):
        return None
    m = _TAXIWAY_SORT_RE.match(tok)
    if m and m.group(2):
        tok = f"{m.group(1)}{int(m.group(2))}"
    return tok


def _taxiway_sort_key(tok: str) -> tuple[str, int]:
    m = _TAXIWAY_SORT_RE.match(tok)
    if not m:
        return (tok, -1)
    return (m.group(1), int(m.group(2)) if m.group(2) else -1)


def _fetch_json(url: str, *, timeout: float = 20.0) -> dict:
    req = urllib.request.Request(url, headers={"User-Agent": "atcaption-airport-index/1.0"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def download_faa_am_taxiways(cache: Path) -> dict[str, list[str]]:
    """Fetch distinct (ident, designator) records from FAA AM_Taxiway services (best-effort)."""
    cache_path = cache / "faa_am_taxiways.json"
    if cache_path.is_file() and cache_path.stat().st_size > 1_000:
        print(f"Using cached FAA AM_Taxiway: {cache_path}")
        return json.loads(cache_path.read_text(encoding="utf-8"))

    by_ident: dict[str, set[str]] = {}
    for svc_name, base_url in (
        ("AM_Taxiway", FAA_AM_TAXIWAY_URL),
        ("Pending_AM_Taxiway", FAA_PENDING_TAXIWAY_URL),
    ):
        offset = 0
        page_size = 2000
        svc_rows = 0
        while True:
            params = urllib.parse.urlencode({
                "where": "1=1",
                "outFields": "FAA_ID,ICAO_ID,DESIGNATOR",
                "returnGeometry": "false",
                "returnDistinctValues": "true",
                "resultOffset": offset,
                "resultRecordCount": page_size,
                "f": "json",
            })
            try:
                data = _fetch_json(f"{base_url}?{params}", timeout=30.0)
            except (urllib.error.URLError, TimeoutError, ValueError, OSError) as exc:
                print(f"FAA {svc_name} skipped (HTTP/network error): {exc}")
                break
            if data.get("error"):
                print(f"FAA {svc_name} skipped (ArcGIS error): {data['error']}")
                break
            feats = data.get("features") or []
            if not feats:
                break
            svc_rows += len(feats)
            for feat in feats:
                attrs = feat.get("attributes") or {}
                des = _clean_taxiway_token(attrs.get("DESIGNATOR") or "")
                if not des:
                    continue
                icao = (attrs.get("ICAO_ID") or "").strip().upper()
                faa = (attrs.get("FAA_ID") or "").strip().upper()
                for key in {k for k in (icao, faa, f"K{faa}" if faa and len(faa) == 3 else "") if k}:
                    by_ident.setdefault(key, set()).add(des)
            if not data.get("exceededTransferLimit") and len(feats) < page_size:
                break
            offset += len(feats)
        print(f"FAA {svc_name}: {svc_rows} distinct rows fetched")

    out = {k: sorted(v, key=_taxiway_sort_key) for k, v in sorted(by_ident.items()) if v}
    if out:
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        cache_path.write_text(json.dumps(out), encoding="utf-8")
    return out


_XPLANE_SIGN_RE = re.compile(r"\{@L\}([A-Z0-9]{1,3})\b")
_XPLANE_BACKOFF_SECS = (2.0, 5.0, 12.0, 25.0)


def _fetch_xplane_json(url: str, *, timeout: float) -> tuple[int, dict | None]:
    """Return (status, parsed_json) on success, (404, None) on not found, or retry on 429/5xx."""
    for attempt in range(len(_XPLANE_BACKOFF_SECS) + 1):
        time.sleep(0.15)
        try:
            return 200, _fetch_json(url, timeout=timeout)
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                return 404, None
            if exc.code in (429, 500, 502, 503, 504) and attempt < len(_XPLANE_BACKOFF_SECS):
                retry_hdr = exc.headers.get("Retry-After") if exc.headers else None
                try:
                    delay = float(retry_hdr) if retry_hdr else _XPLANE_BACKOFF_SECS[attempt]
                except ValueError:
                    delay = _XPLANE_BACKOFF_SECS[attempt]
                time.sleep(min(delay, 30.0))
                continue
            return exc.code, None
        except (urllib.error.URLError, TimeoutError, OSError):
            if attempt < len(_XPLANE_BACKOFF_SECS):
                time.sleep(_XPLANE_BACKOFF_SECS[attempt])
                continue
            return 0, None
        except ValueError:
            return 200, None
    return 0, None


def _fetch_xplane_airport_taxiways(ident: str) -> list[str] | None:
    """Return clean sorted taxiways, ``[]`` if legitimately empty/404, or ``None`` on transient error."""
    status, ap = _fetch_xplane_json(
        f"{XPLANE_GATEWAY_URL}/airport/{urllib.parse.quote(ident)}", timeout=12.0
    )
    if status == 404:
        return []
    if status != 200 or ap is None:
        return None
    scenery_id = (ap.get("airport") or {}).get("recommendedSceneryId")
    if not scenery_id:
        return []
    status2, sc = _fetch_xplane_json(f"{XPLANE_GATEWAY_URL}/scenery/{scenery_id}", timeout=20.0)
    if status2 == 404:
        return []
    if status2 != 200 or sc is None:
        return None
    blob = (sc.get("scenery") or {}).get("masterZipBlob")
    if not blob:
        return []
    try:
        zf = zipfile.ZipFile(io.BytesIO(base64.b64decode(blob)))
    except (zipfile.BadZipFile, ValueError):
        return []
    dats = [n for n in zf.namelist() if n.endswith(".dat")]
    if not dats:
        return []
    text = zf.read(dats[0]).decode("utf-8", errors="replace")
    twys: set[str] = set()
    sign_twys: set[str] = set()
    for line in text.splitlines():
        parts = line.split()
        if not parts:
            continue
        if parts[0] == "1202" and len(parts) >= 6:
            tok = _clean_taxiway_token(" ".join(parts[5:]))
            if tok:
                twys.add(tok)
        elif parts[0] == "20" and len(parts) >= 7:
            for raw_tok in _XPLANE_SIGN_RE.findall(parts[6]):
                tok = _clean_taxiway_token(raw_tok)
                if tok:
                    sign_twys.add(tok)
    chosen = twys or sign_twys
    return sorted(chosen, key=_taxiway_sort_key)


def download_xplane_taxiways(cache: Path, idents: list[str]) -> dict[str, list[str]]:
    """Fetch X-Plane Gateway taxiways for missing US towered airports (cached & checkpointed)."""
    cache_path = cache / "xplane_taxiways.json"
    existing: dict[str, list[str]] = {}
    if cache_path.is_file():
        try:
            existing = json.loads(cache_path.read_text(encoding="utf-8"))
        except ValueError:
            existing = {}

    todo = [i for i in idents if i not in existing]
    if todo:
        print(f"Fetching X-Plane Gateway taxiways for {len(todo)} missing US towered airports ...")
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        done = 0
        stored = 0
        with ThreadPoolExecutor(max_workers=2) as pool:
            futs = {pool.submit(_fetch_xplane_airport_taxiways, ident): ident for ident in todo}
            for fut in as_completed(futs):
                ident = futs[fut]
                res = fut.result()
                if res is not None:
                    existing[ident] = res
                    stored += 1
                done += 1
                if done % 50 == 0 or done == len(todo):
                    cache_path.write_text(json.dumps(existing), encoding="utf-8")
                    print(f"  X-Plane Gateway progress: {done}/{len(todo)} (cached={len(existing)})")
        print(f"X-Plane Gateway finished: {stored}/{len(todo)} new results saved")
    else:
        print(f"Using cached X-Plane Gateway taxiways: {cache_path} ({len(existing)} queried)")
    return existing


def _normalize_vhf_mhz(raw: str | None) -> str | None:
    if not raw:
        return None
    try:
        val = float(raw.strip())
    except ValueError:
        return None
    if not (118.0 <= val <= 136.995):
        return None
    formatted = f"{val:.3f}".rstrip("0")
    if formatted.endswith("."):
        formatted += "0"
    return formatted


def main() -> None:
    parser = argparse.ArgumentParser(prog="build_airport_index", description=__doc__.splitlines()[0])
    parser.add_argument("--cache-dir", type=Path, default=Path("models/cache/ourairports"),
                        help="Where to cache the downloaded source CSV")
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT)
    parser.add_argument("--extra", type=Path, default=None,
                        help="Optional user-maintained CSV appended after the OurAirports rows "
                             "(columns: ident,name,[spoken_name],type,municipality,lat,lon)")
    parser.add_argument("--country", type=str, default="US", help="ISO country code filter (default US)")
    parser.add_argument("--with-runways", action="store_true",
                        help="Also download OurAirports runways.csv and write ident->runways index")
    parser.add_argument("--runways-out", type=Path, default=DEFAULT_RUNWAYS_OUT)
    parser.add_argument("--with-frequencies", action="store_true",
                        help="Also download OurAirports airport-frequencies.csv and write ident->frequencies index")
    parser.add_argument("--frequencies-out", type=Path, default=DEFAULT_FREQUENCIES_OUT)
    parser.add_argument("--with-taxiways", action="store_true",
                        help="Also build ident->taxiways index from FAA AM_Taxiway + X-Plane Gateway")
    parser.add_argument("--taxiways-out", type=Path, default=DEFAULT_TAXIWAYS_OUT)
    args = parser.parse_args()

    src = download_source(args.cache_dir)
    rows: list[dict[str, str]] = []
    seen: set[str] = set()
    with open(src, newline="", encoding="utf-8") as f:
        for r in csv.DictReader(f):
            if r.get("iso_country") != args.country:
                continue
            if r.get("type") == "closed":
                continue
            ident = (r.get("ident") or "").strip()
            if not ident or ident in seen:
                continue
            seen.add(ident)
            rows.append(
                {
                    "ident": ident,
                    "name": (r.get("name") or "").strip(),
                    "spoken_name": derive_spoken_name(r.get("name") or ""),
                    "type": (r.get("type") or "").strip(),
                    "municipality": (r.get("municipality") or "").strip(),
                    "lat": r.get("latitude_deg") or "",
                    "lon": r.get("longitude_deg") or "",
                }
            )
    print(f"OurAirports {args.country} active airports: {len(rows)}")

    if args.extra:
        if not args.extra.exists():
            raise FileNotFoundError(f"Extra CSV not found: {args.extra}")
        added = 0
        with open(args.extra, newline="", encoding="utf-8") as f:
            for r in csv.DictReader(f):
                ident = (r.get("ident") or "").strip()
                if not ident or ident in seen:
                    continue
                seen.add(ident)
                rows.append(
                    {
                        "ident": ident,
                        "name": (r.get("name") or "").strip(),
                        "spoken_name": (r.get("spoken_name") or "").strip() or derive_spoken_name(r.get("name") or ""),
                        "type": (r.get("type") or "small_airport").strip(),
                        "municipality": (r.get("municipality") or "").strip(),
                        "lat": r.get("lat") or "",
                        "lon": r.get("lon") or "",
                    }
                )
                added += 1
        print(f"Extra rows appended: {added}")

    args.out.parent.mkdir(parents=True, exist_ok=True)
    with open(args.out, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=FIELDS)
        writer.writeheader()
        writer.writerows(rows)
    print(f"Wrote {args.out} ({len(rows)} rows, {args.out.stat().st_size / 1e6:.2f} MB)")
    if args.with_runways:
        rw_src = download_runways_source(args.cache_dir)
        by_ident: dict[str, list[str]] = {}
        with open(rw_src, newline="", encoding="utf-8") as f:
            for r in csv.DictReader(f):
                ident = (r.get("airport_ident") or "").strip().upper()
                if ident not in seen or (r.get("closed") or "").strip() == "1":
                    continue
                bucket = by_ident.setdefault(ident, [])
                for col in ("le_ident", "he_ident"):
                    end = (r.get(col) or "").strip().upper()
                    if end and end not in bucket:
                        bucket.append(end)
        args.runways_out.parent.mkdir(parents=True, exist_ok=True)
        with open(args.runways_out, "w", newline="", encoding="utf-8") as f:
            writer = csv.DictWriter(f, fieldnames=["ident", "runways"])
            writer.writeheader()
            for ident in sorted(by_ident):
                writer.writerow({"ident": ident, "runways": "|".join(by_ident[ident])})
        print(f"Wrote {args.runways_out} ({len(by_ident)} airports with runways)")
    if args.with_frequencies:
        freq_src = download_frequencies_source(args.cache_dir)
        freqs_by_ident: dict[str, list[str]] = {}
        with open(freq_src, newline="", encoding="utf-8") as f:
            for r in csv.DictReader(f):
                ident = (r.get("airport_ident") or "").strip().upper()
                if ident not in seen:
                    continue
                norm = _normalize_vhf_mhz(r.get("frequency_mhz"))
                if not norm:
                    continue
                bucket = freqs_by_ident.setdefault(ident, [])
                if norm not in bucket:
                    bucket.append(norm)
        args.frequencies_out.parent.mkdir(parents=True, exist_ok=True)
        with open(args.frequencies_out, "w", newline="", encoding="utf-8") as f:
            writer = csv.DictWriter(f, fieldnames=["ident", "frequencies"])
            writer.writeheader()
            for ident in sorted(freqs_by_ident):
                writer.writerow({"ident": ident, "frequencies": "|".join(freqs_by_ident[ident])})
        print(f"Wrote {args.frequencies_out} ({len(freqs_by_ident)} airports with VHF COM frequencies)")
    if args.with_taxiways:
        freq_src = download_frequencies_source(args.cache_dir)
        towered_idents: set[str] = set()
        with open(freq_src, newline="", encoding="utf-8") as f:
            for r in csv.DictReader(f):
                ident = (r.get("airport_ident") or "").strip().upper()
                typ = (r.get("type") or "").strip().upper()
                if ident in seen and typ in ("TWR", "GND", "TOWER", "GROUND"):
                    towered_idents.add(ident)

        faa_twys = download_faa_am_taxiways(args.cache_dir)
        twys_by_ident: dict[str, list[str]] = {}
        for ident in seen:
            vals = faa_twys.get(ident)
            if vals:
                twys_by_ident[ident] = vals

        missing_towered = sorted(i for i in towered_idents if i not in twys_by_ident)
        xp_twys = download_xplane_taxiways(args.cache_dir, missing_towered)
        for ident in missing_towered:
            vals = xp_twys.get(ident)
            if vals:
                twys_by_ident[ident] = vals

        args.taxiways_out.parent.mkdir(parents=True, exist_ok=True)
        with open(args.taxiways_out, "w", newline="", encoding="utf-8") as f:
            writer = csv.DictWriter(f, fieldnames=["ident", "taxiways"])
            writer.writeheader()
            for ident in sorted(twys_by_ident):
                writer.writerow({"ident": ident, "taxiways": "|".join(twys_by_ident[ident])})
        print(f"Wrote {args.taxiways_out} ({len(twys_by_ident)} airports with taxiways)")
    print("Source: OurAirports (public domain) — credit appreciated, not required.")


if __name__ == "__main__":
    main()
