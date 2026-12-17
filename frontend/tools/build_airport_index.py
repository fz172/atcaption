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
import csv
import sys
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

from atcaption.airports import derive_spoken_name

OURAIRPORTS_URL = "https://davidmegginson.github.io/ourairports-data/airports.csv"
OURAIRPORTS_RUNWAYS_URL = "https://davidmegginson.github.io/ourairports-data/runways.csv"
OURAIRPORTS_FREQUENCIES_URL = "https://davidmegginson.github.io/ourairports-data/airport-frequencies.csv"
DEFAULT_OUT = Path("config/airport_coords.csv")
DEFAULT_RUNWAYS_OUT = Path("config/airport_runways.csv")
DEFAULT_FREQUENCIES_OUT = Path("config/airport_frequencies.csv")
FIELDS = ["ident", "name", "spoken_name", "type", "municipality", "lat", "lon"]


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
    print("Source: OurAirports (public domain) — credit appreciated, not required.")


if __name__ == "__main__":
    main()
