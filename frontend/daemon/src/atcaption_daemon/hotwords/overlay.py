"""Airport overlay generator (REQUIREMENTS §8, task P1.6).

Given a location (GPS fix or airport-code centroid) and a hotword radius,
selects the nearest airports from ``config/airport_coords.csv`` and produces
Title-Cased spoken-name phrases for the CrispASR hotword stack — the daemon
side of ``frontend/tools/find_airports.py``.

Reuse rules (§12.4, B10): the actual index/search logic lives in the shared
``atcaption.airports`` module and is loaded at runtime through
``atcaption_daemon.shared`` — never vendored, never copied. The daemon adds
only the **nm path** (B5: explicit 1 nm = 1.852 km conversion at the call
site; the shared module's km interface stays untouched) and the overlay
identity used for diagnostics.

Note on boosts: the runtime honors per-phrase ``^N`` suffixes in server mode
(endpoint bonus; the request scalar ``hotwords_boost`` stays the start/
continuation default — see the stack module note). Overlay phrases here stay
plain (uniformly weighted, matching ``find_airports.py`` output) and ride the
request-level boost (§8 layer 3); only hand-tuned static-file entries carry
explicit ``^N``.
"""

from __future__ import annotations

import hashlib
import time
from dataclasses import dataclass
from pathlib import Path
from types import ModuleType
from typing import Any

from atcaption_daemon import shared

__all__ = [
    "KM_PER_NM",
    "AirportOverlay",
    "find_airports_module",
    "find_by_ident",
    "generate_overlay",
    "ident_candidates",
    "load_airport_records",
]

#: B5 — explicit nm support: 1 nautical mile = 1.852 km (exact, by definition).
KM_PER_NM = 1.852

#: Default number of nearest airports in the overlay (§8 "K nearest").
DEFAULT_TOP_K = 12

#: Default facility-type filter — mirrors ``frontend/tools/find_airports.py``
#: (§8: the daemon overlay uses "exactly the logic" of that tool). Excludes
#: the ~8 k heliports (hospital pads, etc.) from the hotword overlay.
DEFAULT_TYPES = frozenset(
    {"small_airport", "medium_airport", "large_airport", "seaplane_base", "balloonport"}
)

def _find_repo_root(start: Path) -> Path:
    """Locate repo root without assuming a fixed parent depth (safe in wheels)."""
    resolved = start.resolve()
    for parent in resolved.parents:
        if (parent / "config").is_dir() and (parent / "pyproject.toml").is_file():
            return parent
    return Path.cwd()


#: Production staging (P5) overrides these via constructor arguments / CLI flags.
REPO_ROOT = _find_repo_root(Path(__file__))
CONFIG_DIR = REPO_ROOT / "config"
ATC_HOTWORDS_FILE = CONFIG_DIR / "atc_hotwords.txt"
AIRLINES_HOTWORDS_FILE = CONFIG_DIR / "aircraft_airlines_hotwords.txt"
AIRPORT_INDEX_FILE = CONFIG_DIR / "airport_coords.csv"


def find_airports_module(src_dir: str | None = None) -> ModuleType:
    """The shared ``atcaption.airports`` module (loaded via the B10 strategy)."""
    return shared.airports_module(src_dir)


def load_airport_records(
    index_path: Path | str | None = None, src_dir: str | None = None
) -> list[Any]:
    """Load the airport index once (the stack manager caches this).

    Defaults to the daemon's ``config/airport_coords.csv`` (not the shared
    module's CWD-relative default — the daemon must not depend on CWD).
    """
    mod = find_airports_module(src_dir)
    path = index_path if index_path is not None else AIRPORT_INDEX_FILE
    return mod.load_airport_index(path)


def ident_candidates(ident: str) -> tuple[str, ...]:
    """Candidate index keys in priority order for ICAO / US FAA LID lookup.

    Supports exact codes (``KE16``, ``KPAO``, ``PANC``, ``00A``), 3-char FAA
    LIDs mapped to CONUS ``K`` (``E16`` → ``KE16``) or AK/HI ``P``
    (``ANC`` → ``PANC``), and 4-char ``K``-prefixed queries whose index row
    omits the prefix (``K00A`` → ``00A``).
    """
    if not ident:
        return ()
    key = ident.strip().upper()
    if not key:
        return ()
    cands: list[str] = [key]
    if len(key) == 3:
        cands.append(f"K{key}")
        if key.isalpha():
            cands.append(f"P{key}")
    elif len(key) == 4 and key.startswith("K"):
        cands.append(key[1:])
    return tuple(cands)


def find_by_ident(records: list[Any], ident: str) -> Any | None:
    """Case-insensitive ICAO / FAA ident lookup for ``set_location``.

    Checks :func:`ident_candidates` in priority order so an exact match always
    wins before prefix expansion (e.g. ``E16`` resolves to ``KE16``). Returns
    None when no candidate matches (invalid idents are rejected — §8/P1.6).
    """
    cands = ident_candidates(ident)
    if not cands:
        return None
    by_key: dict[str, Any] = {}
    for rec in records:
        k = rec.ident.strip().upper()
        if k and k not in by_key:
            by_key[k] = rec
    for cand in cands:
        rec = by_key.get(cand)
        if rec is not None:
            return rec
    return None


@dataclass(frozen=True, slots=True)
class AirportOverlay:
    """A generated airport hotword overlay.

    ``overlay_id`` is a deterministic content hash (diagnostics, §8/P1.5:
    "assigns hotword_overlay_id"; P2 diagnostics JSONL records which overlay
    was active per utterance). Identical inputs → identical id.
    """

    phrases: tuple[str, ...]
    overlay_id: str
    lat: float
    lon: float
    radius_nm: float
    top_k: int
    generated_at: float

    def __bool__(self) -> bool:
        return bool(self.phrases)


def generate_overlay(
    mod: ModuleType,
    records: list[Any],
    *,
    lat: float,
    lon: float,
    radius_nm: float,
    top_k: int = DEFAULT_TOP_K,
    types: frozenset[str] | set[str] | None = DEFAULT_TYPES,
    generated_at: float | None = None,
) -> AirportOverlay:
    """Nearest-airport overlay for (lat, lon, radius_nm).

    ``mod`` is the shared airports module (from :func:`find_airports_module`);
    passing it explicitly keeps this function pure/testable. The nm→km
    conversion happens here, at the call site (B5). ``types`` defaults to the
    find_airports.py filter (heliports excluded); pass ``None`` for all types.
    """
    radius_km = radius_nm * KM_PER_NM
    hits = mod.find_airports_near(records, lat, lon, radius_km, top_k, types=types)
    phrases = tuple(mod.hotword_phrase(rec.spoken_name) for rec, _ in hits)
    overlay_id = _overlay_id(phrases, lat, lon, radius_nm, top_k)
    return AirportOverlay(
        phrases=phrases,
        overlay_id=overlay_id,
        lat=lat,
        lon=lon,
        radius_nm=radius_nm,
        top_k=top_k,
        generated_at=generated_at if generated_at is not None else time.time(),
    )


def _overlay_id(phrases: tuple[str, ...], lat: float, lon: float, radius_nm: float, top_k: int) -> str:
    payload = "|".join(
        [f"{lat:.4f}", f"{lon:.4f}", f"{radius_nm:g}", str(top_k), *phrases]
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:12]
