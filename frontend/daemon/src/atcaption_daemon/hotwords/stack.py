"""Hotword stack manager (REQUIREMENTS §8, task P1.5).

Assembles the effective per-request hotword payload from four layers (§8):

1. ``config/atc_hotwords.txt`` — generic FAA/CTAF phraseology
2. ``config/aircraft_airlines_hotwords.txt`` — aircraft types + US airlines
3. the generated airport overlay (:mod:`atcaption_daemon.hotwords.overlay`)
4. the ownship callsign, included as a hotword (B2)

Dynamic GDL 90 ``0x14`` traffic callsigns are deliberately **not** a payload
layer (§8 trie discipline, verified on KPAO/E16: injecting 20–30 dynamic
tails regressed non-callsign tokens like runways and AWOS numbers) — the
runtime feeds them to post-processing via ``PostProcessContext.nearby_callsigns``
instead (:mod:`atcaption.postprocess.adsb_callsign`).

**Rebuild semantics (the P1.5 core):** ``update()`` rebuilds the overlay and
swaps the new :class:`HotwordStack` in under a single atomic reference
assignment. In-flight ``/inference`` requests already hold their own snapshot
(``current()``), so a location/radius/callsign change **never interrupts
running inference**; the new stack applies from the next segment. Regeneration
is a local CSV query (~25 k rows, tens of ms) — no I/O beyond the static
files at construction.

Every stack carries a monotonic ``version`` and the overlay's
``overlay_id`` for diagnostics (§8/P2: the JSONL records which stack was
active per utterance).

Boost note (amended 2026-12-17): per-phrase ``^N`` suffixes ARE honored in
server mode. The CrispASR runtime parses ``word^weight`` per phrase
(``core_context_bias::build_trie``): the suffix is stripped for matching and
the weight becomes that phrase's endpoint/completion bonus, while the request
scalar ``hotwords_boost`` remains the start/continuation bias applied to every
phrase (verified against the runtime source + the vendored binary 2026-12-17:
a ``^N``-suffixed phrase biases identically to its plain form, so suffixes are
safe to pass through). The manager therefore passes static-file ``^N`` suffixes
through untouched; the callsign stays a plain layer-4 phrase riding the
request-level boost (B2).
"""

from __future__ import annotations

import logging
import re
import threading
from dataclasses import dataclass, field
from pathlib import Path
from types import ModuleType
from typing import Any

from atcaption_daemon.hotwords import overlay as overlay_mod

__all__ = [
    "HotwordStack",
    "HotwordStackManager",
    "Location",
    "sanitize_callsign",
]

#: B5 default hotword radius (§4 #3).
DEFAULT_RADIUS_NM = 50.0

#: Request-level logit boost (crispasr file-format default is 2.0). In server
#: mode this scalar is the start/continuation bias applied to every phrase;
#: per-phrase ``^N`` suffixes add their own endpoint bonus on top (§6.1).
DEFAULT_BOOST = 2.0

# Static-file defaults live in overlay.py (avoids a circular import);
# production staging (P5) overrides them via constructor arguments.
ATC_HOTWORDS_FILE = overlay_mod.ATC_HOTWORDS_FILE
AIRLINES_HOTWORDS_FILE = overlay_mod.AIRLINES_HOTWORDS_FILE
AIRPORT_INDEX_FILE = overlay_mod.AIRPORT_INDEX_FILE
AIRPORT_RUNWAYS_FILE = overlay_mod.CONFIG_DIR / "airport_runways.csv"
AIRPORT_FREQUENCIES_FILE = overlay_mod.CONFIG_DIR / "airport_frequencies.csv"
AIRPORT_TAXIWAYS_FILE = overlay_mod.CONFIG_DIR / "airport_taxiways.csv"

_LOG = logging.getLogger("atcaption_daemon.hotwords.stack")
_UNSET: Any = object()

# Ownship callsign: alnum + dash + space, 1–16 chars (covers tail numbers and
# airline callsigns like "Speedbird 123"). Over-long input is REJECTED, never
# silently truncated — a mangled callsign is worse than none (B2).
_CALLSIGN_MAX = 16
_CALLSIGN_RE = re.compile(r"^[A-Z0-9][A-Z0-9\- ]{0,15}$", re.IGNORECASE)


@dataclass(frozen=True, slots=True)
class Location:
    """Active location for overlay generation (§8).

    ``source`` is ``"gps"`` (a valid GPS fix — GDL 90 ownship or the
    standalone NMEA fallback) or ``"manual"`` (the airport-code centroid the
    user picked). The UI shows which is active.
    """

    lat: float
    lon: float
    source: str = "manual"
    ident: str | None = None

    def __post_init__(self) -> None:
        if not -90.0 <= self.lat <= 90.0:
            raise ValueError(f"latitude out of range: {self.lat}")
        if not -180.0 <= self.lon <= 180.0:
            raise ValueError(f"longitude out of range: {self.lon}")
        if self.source not in ("gps", "manual"):
            raise ValueError(f"location source must be 'gps' or 'manual', got {self.source!r}")


@dataclass(frozen=True, slots=True)
class HotwordStack:
    """An immutable snapshot of the effective hotword payload.

    The pipeline snapshots this per request (``current()``) and hands
    ``hotwords``/``boost`` to :class:`ServerTranscriber`; ``version`` and
    ``overlay_id`` ride along into diagnostics.
    """

    hotwords: tuple[str, ...]
    boost: float
    version: int
    callsign: str | None = None
    location: Location | None = None
    radius_nm: float = DEFAULT_RADIUS_NM
    overlay_id: str | None = None
    layer_counts: dict[str, int] = field(default_factory=dict)
    active_airport: str | None = None
    overlay_airports: tuple[str, ...] = ()
    active_runways: tuple[str, ...] = ()
    active_frequencies: tuple[str, ...] = ()
    active_taxiways: tuple[str, ...] = ()
    #: Static file layers as loaded (diagnostics: the Diagnostics tab shows
    #: the effective stack split static vs. dynamic; §8 layers 1+2).
    static_atc: tuple[str, ...] = ()
    static_airlines: tuple[str, ...] = ()

    def __bool__(self) -> bool:
        return bool(self.hotwords)


def _parse_hotword_file(path: Path) -> list[str]:
    """One phrase per line; ``#`` comments and blanks skipped.

    Per-phrase ``^N`` boost suffixes are passed through untouched — the
    runtime parses them as endpoint bonuses (see the module boost note).
    """
    phrases: list[str] = []
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        _LOG.warning("hotword file unreadable (%s): %s", path, exc)
        return phrases
    for line in text.splitlines():
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        phrases.append(s)
    return phrases


def _sanitize_callsign(raw: str | None) -> str | None:
    """Normalize user-entered ownship callsign; None when unusable (B2)."""
    if not raw:
        return None
    s = " ".join(raw.split()).upper()
    if not s or len(s) > _CALLSIGN_MAX or not _CALLSIGN_RE.match(s):
        return None
    return s


#: Public alias — the IPC command layer validates ``set_callsign`` with this
#: (reject, never truncate) before touching the settings store (B2).
sanitize_callsign = _sanitize_callsign


def _dedup(phrases: list[str]) -> list[str]:
    """Case-sensitive dedup, first occurrence wins, order preserved.

    CrispASR's hotword trie tokenizes phrases case-sensitively, so casing
    variants (e.g. "dew point" and "Dew point") tokenize distinctly and must
    both be kept.
    """
    seen: set[str] = set()
    out: list[str] = []
    for p in phrases:
        if p not in seen:
            seen.add(p)
            out.append(p)
    return out


class HotwordStackManager:
    """Thread-safe owner of the current :class:`HotwordStack` (§8).

    Construction loads the two static files and the airport index once.
    ``update()`` is the only mutator; ``current()`` is the only reader the
    pipeline needs. The swap is a single attribute assignment under a lock —
    concurrent readers always see a complete, consistent stack.
    """

    def __init__(
        self,
        *,
        config_dir: Path | None = None,
        atc_file: Path | Any = _UNSET,
        airlines_file: Path | Any = _UNSET,
        index_file: Path | Any = _UNSET,
        runways_file: Path | None | Any = _UNSET,
        frequencies_file: Path | None | Any = _UNSET,
        taxiways_file: Path | None | Any = _UNSET,
        boost: float = DEFAULT_BOOST,
        top_k: int = overlay_mod.DEFAULT_TOP_K,
        src_dir: str | None = None,
        airports_mod: ModuleType | None = None,
        load_index: bool = True,
    ) -> None:
        base = Path(config_dir) if config_dir is not None else overlay_mod.CONFIG_DIR
        atc_path = base / "atc_hotwords.txt" if atc_file is _UNSET else Path(atc_file)
        airlines_path = (
            base / "aircraft_airlines_hotwords.txt"
            if airlines_file is _UNSET
            else Path(airlines_file)
        )
        index_path = base / "airport_coords.csv" if index_file is _UNSET else Path(index_file)
        resolved_runways: Path | None = (
            base / "airport_runways.csv" if runways_file is _UNSET else runways_file
        )
        resolved_frequencies: Path | None = (
            base / "airport_frequencies.csv" if frequencies_file is _UNSET else frequencies_file
        )
        resolved_taxiways: Path | None = (
            base / "airport_taxiways.csv" if taxiways_file is _UNSET else taxiways_file
        )
        self._atc = _parse_hotword_file(atc_path)
        self._airlines = _parse_hotword_file(airlines_path)
        self._mod = airports_mod if airports_mod is not None else overlay_mod.find_airports_module(src_dir)
        self._records: list = []
        self._overlay_records: list = []
        self._by_ident: dict[str, object] = {}
        self._runways_by_ident: dict[str, tuple[str, ...]] = {}
        self._frequencies_by_ident: dict[str, tuple[str, ...]] = {}
        self._taxiways_by_ident: dict[str, tuple[str, ...]] = {}
        if load_index:
            if not index_path.is_file():
                raise FileNotFoundError(
                    f"airport index not found: {index_path} (run frontend/tools/build_airport_index.py)"
                )
            self._records = self._mod.load_airport_index(index_path)
            self._overlay_records = [
                r for r in self._records if r.type in overlay_mod.DEFAULT_TYPES
            ]
            for rec in self._records:
                key = rec.ident.strip().upper()
                if key and key not in self._by_ident:
                    self._by_ident[key] = rec
                rec_rws = getattr(rec, "runways", ())
                if key and rec_rws:
                    self._runways_by_ident[key] = tuple(rec_rws)
            if resolved_runways is not None and hasattr(self._mod, "load_runways_index"):
                for k, v in self._mod.load_runways_index(resolved_runways).items():
                    self._runways_by_ident.setdefault(k, v)
            if resolved_frequencies is not None and hasattr(self._mod, "load_frequencies_index"):
                for k, v in self._mod.load_frequencies_index(resolved_frequencies).items():
                    self._frequencies_by_ident.setdefault(k, v)
            if resolved_taxiways is not None and hasattr(self._mod, "load_taxiways_index"):
                for k, v in self._mod.load_taxiways_index(resolved_taxiways).items():
                    self._taxiways_by_ident.setdefault(k, v)
        self._boost = float(boost)
        self._top_k = int(top_k)

        self._lock = threading.RLock()
        self._stack = self._build(1, None, DEFAULT_RADIUS_NM, None)
        self._key: tuple | None = (None, float(DEFAULT_RADIUS_NM), None)

    # -- public API --------------------------------------------------------------

    def current(self) -> HotwordStack:
        """The stack snapshot for the next request (atomic reference read)."""
        with self._lock:
            return self._stack

    def find_airport(self, ident: str):
        """Case-insensitive ICAO / FAA ident lookup in the loaded airport index.

        Backs the ``set_location`` command (§8): tries :func:`ident_candidates`
        in priority order (so ``E16`` resolves to ``KE16``), returning None when
        not found — the caller rejects, it never guesses.
        """
        for cand in overlay_mod.ident_candidates(ident):
            rec = self._by_ident.get(cand)
            if rec is not None:
                return rec
        return None

    def update(
        self,
        *,
        location: Location | None = None,
        radius_nm: float = DEFAULT_RADIUS_NM,
        callsign: str | None = None,
    ) -> HotwordStack:
        """Rebuild on location/radius/callsign change; no-op when unchanged.

        Returns the (possibly new) stack. Safe to call from the IPC command
        thread while inference runs: the swap never blocks or invalidates
        in-flight requests (§8 "must not interrupt in-flight inference").
        """
        key = (
            None if location is None else (location.lat, location.lon, location.source, location.ident),
            float(radius_nm),
            _sanitize_callsign(callsign),
        )
        with self._lock:
            if key == self._key:
                return self._stack  # idempotent: no version bump, no rebuild
            self._stack = self._build(self._stack.version + 1, location, radius_nm, key[2])
            self._key = key
            return self._stack

    @property
    def version(self) -> int:
        with self._lock:
            return self._stack.version

    # -- internals -----------------------------------------------------------------

    def _build(
        self, version: int, location: Location | None, radius_nm: float, callsign: str | None
    ) -> HotwordStack:
        # Caller holds self._lock (RLock); no acquisition here.
        phrases: list[str] = []
        layers: dict[str, int] = {}

        # Layer 1+2: static files (§8 order).
        phrases.extend(self._atc)
        layers["atc"] = len(self._atc)
        phrases.extend(self._airlines)
        layers["airlines"] = len(self._airlines)

        # Layer 3: airport overlay (only when a location is active).
        overlay_id: str | None = None
        overlay_airports: tuple[str, ...] = ()
        active_airport: str | None = None
        active_runways: tuple[str, ...] = ()
        active_frequencies: tuple[str, ...] = ()
        active_taxiways: tuple[str, ...] = ()
        if location is not None:
            if self._overlay_records:
                ov = overlay_mod.generate_overlay(
                    self._mod,
                    self._overlay_records,
                    lat=location.lat,
                    lon=location.lon,
                    radius_nm=radius_nm,
                    top_k=self._top_k,
                    types=None,
                )
                phrases.extend(ov.phrases)
                overlay_id = ov.overlay_id
                overlay_airports = ov.phrases
                layers["overlay"] = len(ov.phrases)
            active_rec = self.find_airport(location.ident) if location.ident else None
            if active_rec is not None:
                active_airport = self._mod.hotword_phrase(active_rec.spoken_name)
                active_runways = self._lookup_runways(active_rec.ident)
                active_frequencies = self._lookup_frequencies(active_rec.ident)
                active_taxiways = self._lookup_taxiways(active_rec.ident)
            else:
                if overlay_airports:
                    active_airport = overlay_airports[0]
                if location.ident:
                    active_runways = self._lookup_runways(location.ident)
                    active_frequencies = self._lookup_frequencies(location.ident)
                    active_taxiways = self._lookup_taxiways(location.ident)
                elif self._overlay_records:
                    nearest = self._mod.find_airports_near(
                        self._overlay_records,
                        location.lat,
                        location.lon,
                        radius_nm * overlay_mod.KM_PER_NM,
                        1,
                        types=None,
                    )
                    if nearest:
                        active_runways = self._lookup_runways(nearest[0][0].ident)
                        active_frequencies = self._lookup_frequencies(nearest[0][0].ident)
                        active_taxiways = self._lookup_taxiways(nearest[0][0].ident)

        # Layer 4: ownship callsign (B2 — always present when set).
        if callsign:
            phrases.append(callsign)
            layers["callsign"] = 1

        deduped = _dedup(phrases)
        layers["total"] = len(deduped)
        return HotwordStack(
            hotwords=tuple(deduped),
            boost=self._boost,
            version=version,
            callsign=callsign,
            location=location,
            radius_nm=float(radius_nm),
            overlay_id=overlay_id,
            layer_counts=layers,
            active_airport=active_airport,
            overlay_airports=overlay_airports,
            active_runways=active_runways,
            active_frequencies=active_frequencies,
            active_taxiways=active_taxiways,
            static_atc=tuple(self._atc),
            static_airlines=tuple(self._airlines),
        )

    def _lookup_runways(self, ident: str) -> tuple[str, ...]:
        for cand in overlay_mod.ident_candidates(ident):
            rws = self._runways_by_ident.get(cand)
            if rws:
                return rws
        return ()

    def _lookup_frequencies(self, ident: str) -> tuple[str, ...]:
        for cand in overlay_mod.ident_candidates(ident):
            freqs = self._frequencies_by_ident.get(cand)
            if freqs:
                return freqs
        return ()

    def _lookup_taxiways(self, ident: str) -> tuple[str, ...]:
        for cand in overlay_mod.ident_candidates(ident):
            twys = self._taxiways_by_ident.get(cand)
            if twys:
                return twys
        return ()
