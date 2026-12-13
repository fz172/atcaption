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
DEFAULT_OUT = Path("config/airport_coords.csv")
FIELDS = ["ident", "name", "spoken_name", "type", "municipality", "lat", "lon"]


def download_source(cache: Path) -> Path:
    """Download (or reuse cached) OurAirports airports.csv."""
    cache.mkdir(parents=True, exist_ok=True)
    dst = cache / "ourairports_airports.csv"
    if dst.exists() and dst.stat().st_size > 1_000_000:
        print(f"Using cached source: {dst}")
        return dst
    print(f"Downloading {OURAIRPORTS_URL} ...")
    urllib.request.urlretrieve(OURAIRPORTS_URL, dst)
    print(f"Saved {dst} ({dst.stat().st_size / 1e6:.1f} MB)")
    return dst


def main() -> None:
    parser = argparse.ArgumentParser(prog="build_airport_index", description=__doc__.splitlines()[0])
    parser.add_argument("--cache-dir", type=Path, default=Path("models/cache/ourairports"),
                        help="Where to cache the downloaded source CSV")
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT)
    parser.add_argument("--extra", type=Path, default=None,
                        help="Optional user-maintained CSV appended after the OurAirports rows "
                             "(columns: ident,name,[spoken_name],type,municipality,lat,lon)")
    parser.add_argument("--country", type=str, default="US", help="ISO country code filter (default US)")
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
    print("Source: OurAirports (public domain) — credit appreciated, not required.")


if __name__ == "__main__":
    main()
