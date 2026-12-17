"""Airport coordinate index: loading, distance search, and spoken-name derivation.

Powers location-aware hotword generation for CrispASR inference (see
``scripts/find_airports.py`` and ``scripts/build_airport_index.py``). The index
file is a CSV with columns ``ident,name,spoken_name,type,municipality,lat,lon``
generated from the public-domain OurAirports dataset.

All functions are dependency-free (stdlib only) so they work in every venv,
including the lean inference environments.
"""

from __future__ import annotations

import csv
import heapq
import math
import re
from dataclasses import dataclass
from pathlib import Path

EARTH_RADIUS_KM = 6371.0088  # mean Earth radius (IUGG)

DEFAULT_INDEX_PATH = Path("config/airport_coords.csv")

# Trailing facility-type phrases stripped (longest first) when deriving the
# spoken name from a full airport name. Iterated until stable.
_SUFFIX_RE = re.compile(
    r"\s+(?:"
    r"Municipal|Regional|County|State|Memorial|International|Intl|Executive|Public|General"
    r")?\s*"
    r"(?:Airport|Airfield|Airstrip|Heliport|Air(?:\s|-)?park|Air Center|Seaplane Base|Landing\s+(?:Strip|Field))"
    r"$",
    re.IGNORECASE,
)
_PAREN_RE = re.compile(r"\s*\([^)]*\)\s*")


def derive_spoken_name(name: str) -> str:
    """Reduce a full airport name to the phrase used in radio speech.

    ``"Paso Robles Municipal Airport"`` -> ``"Paso Robles"``;
    ``"International Airport"``-style compounds drop the modifier too;
    ``"Lihue Airport"`` -> ``"Lihue"``. Strips parentheticals, ``" / Alias"``
    segments, and trailing facility-type suffixes (airport, airfield,
    international/municipal airport, airpark, heliport, ...); keeps only the
    place name. Never returns empty -- a name that is nothing but a type word
    is returned unchanged.
    """
    s = _PAREN_RE.sub(" ", name)
    if " / " in s:
        s = s.split(" / ")[0]
    # "Reid-Hillview Airport of Santa Clara County" -> "Reid-Hillview"
    m = re.search(r"\s+Airport\s+of\s+", s, re.IGNORECASE)
    if m:
        s = s[: m.start()]
    s = re.sub(r"\s+", " ", s).strip(" ,")
    # Iteratively strip trailing type suffixes (e.g. "Regional Airport").
    prev = None
    while prev != s:
        prev = s
        candidate = _SUFFIX_RE.sub("", s).strip(" ,")
        if candidate:
            s = candidate
    return s


@dataclass(frozen=True)
class AirportRecord:
    ident: str
    name: str
    spoken_name: str
    type: str
    municipality: str
    lat: float
    lon: float
    runways: tuple[str, ...] = ()


def _parse_runways_cell(raw: str | None) -> tuple[str, ...]:
    if not raw:
        return ()
    return tuple(part.strip() for part in raw.split("|") if part.strip())


def load_runways_index(path: Path | str) -> dict[str, tuple[str, ...]]:
    """Load an optional ``ident,runways`` CSV index (returns {} if absent)."""
    p = Path(path)
    if not p.is_file():
        return {}
    out: dict[str, tuple[str, ...]] = {}
    with open(p, newline="", encoding="utf-8") as f:
        for row in csv.DictReader(f):
            ident = (row.get("ident") or "").strip().upper()
            rws = _parse_runways_cell(row.get("runways"))
            if ident and rws:
                out[ident] = rws
    return out


def load_frequencies_index(path: Path | str) -> dict[str, tuple[str, ...]]:
    """Load an optional ``ident,frequencies`` CSV index (returns {} if absent)."""
    p = Path(path)
    if not p.is_file():
        return {}
    out: dict[str, tuple[str, ...]] = {}
    with open(p, newline="", encoding="utf-8") as f:
        for row in csv.DictReader(f):
            ident = (row.get("ident") or "").strip().upper()
            freqs = _parse_runways_cell(row.get("frequencies"))
            if ident and freqs:
                out[ident] = freqs
    return out


def load_taxiways_index(path: Path | str) -> dict[str, tuple[str, ...]]:
    """Load an optional ``ident,taxiways`` CSV index (returns {} if absent)."""
    p = Path(path)
    if not p.is_file():
        return {}
    out: dict[str, tuple[str, ...]] = {}
    with open(p, newline="", encoding="utf-8") as f:
        for row in csv.DictReader(f):
            ident = (row.get("ident") or "").strip().upper()
            twys = _parse_runways_cell(row.get("taxiways"))
            if ident and twys:
                out[ident] = twys
    return out


def load_airport_index(path: Path | str = DEFAULT_INDEX_PATH) -> list[AirportRecord]:
    """Load the airport coordinate index CSV into memory."""
    path = Path(path)
    if not path.exists():
        raise FileNotFoundError(
            f"Airport index not found: {path}. Run scripts/build_airport_index.py first."
        )
    records: list[AirportRecord] = []
    with open(path, newline="", encoding="utf-8") as f:
        for row in csv.DictReader(f):
            try:
                lat = float(row["lat"])
                lon = float(row["lon"])
            except (KeyError, ValueError, TypeError):
                continue  # skip malformed rows rather than fail the whole index
            records.append(
                AirportRecord(
                    ident=row.get("ident", "").strip(),
                    name=row.get("name", "").strip(),
                    spoken_name=(row.get("spoken_name") or "").strip() or derive_spoken_name(row.get("name", "")),
                    type=row.get("type", "").strip(),
                    municipality=row.get("municipality", "").strip(),
                    lat=lat,
                    lon=lon,
                    runways=_parse_runways_cell(row.get("runways")),
                )
            )
    if not records:
        raise ValueError(f"No usable rows in airport index: {path}")
    return records


def haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Great-circle distance in km between two WGS84 points."""
    phi1, phi2 = math.radians(lat1), math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlmb = math.radians(lon2 - lon1)
    a = math.sin(dphi / 2) ** 2 + math.cos(phi1) * math.cos(phi2) * math.sin(dlmb / 2) ** 2
    a = min(1.0, max(0.0, a))
    return 2 * EARTH_RADIUS_KM * math.asin(math.sqrt(a))


def find_airports_near(
    records: list[AirportRecord],
    lat: float,
    lon: float,
    radius_km: float,
    top_k: int,
    types: set[str] | None = None,
) -> list[tuple[AirportRecord, float]]:
    """Airports within ``radius_km`` of (lat, lon), nearest first, deduplicated.

    Deduplicates by spoken name (keeping the nearest instance) so the result is
    a clean hotword list. Capped at ``top_k`` entries. ``types`` optionally
    restricts facility types (e.g. ``{"small_airport"}``).
    """
    if not (-90.0 <= lat <= 90.0):
        raise ValueError(f"latitude out of range: {lat}")
    if not (-180.0 <= lon <= 180.0):
        raise ValueError(f"longitude out of range: {lon}")
    if radius_km <= 0:
        raise ValueError(f"radius must be positive: {radius_km}")
    if top_k <= 0:
        raise ValueError(f"top_k must be positive: {top_k}")

    # Conservative lat/lon bounding box skips >95% of airports before haversine trig.
    dlat = math.degrees(radius_km / EARTH_RADIUS_KM) + 1e-6
    lat_min, lat_max = lat - dlat, lat + dlat
    max_abs_lat = min(90.0, max(abs(lat_min), abs(lat_max)))
    cos_lat = math.cos(math.radians(max_abs_lat))
    dlon = 180.0 if (cos_lat < 1e-6 or max_abs_lat >= 90.0) else min(180.0, dlat / cos_lat + 1e-6)

    best_by_name: dict[str, tuple[AirportRecord, float]] = {}
    for rec in records:
        if types is not None and rec.type not in types:
            continue
        if rec.lat < lat_min or rec.lat > lat_max:
            continue
        if dlon < 180.0:
            lon_diff = abs(rec.lon - lon)
            if lon_diff > dlon and (360.0 - lon_diff) > dlon:
                continue
        d = haversine_km(lat, lon, rec.lat, rec.lon)
        if d <= radius_km:
            key = rec.spoken_name.lower()
            prev = best_by_name.get(key)
            if prev is None or d < prev[1]:
                best_by_name[key] = (rec, d)

    return heapq.nsmallest(top_k, best_by_name.values(), key=lambda t: t[1])


_HOTWORD_STRIP_RE = re.compile(r"[,'\"`()\.]")


def hotword_phrase(spoken_name: str) -> str:
    """Clean a spoken name for use as a CrispASR hotword phrase.

    Removes punctuation that would fragment Aho-Corasick token matching,
    collapses whitespace, and enforces title case (the runtime tokenizes the
    phrase as written; proper nouns must match the model's emitted casing).
    """
    s = _HOTWORD_STRIP_RE.sub(" ", spoken_name)
    s = re.sub(r"\s+", " ", s).strip()
    return " ".join(w[:1].upper() + w[1:] for w in s.split(" "))
