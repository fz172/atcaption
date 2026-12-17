"""Rolling TTL memory of high-confidence US N-numbers seen in session speech.

Runs inside ``atcaption-daemon`` (pure Python stdlib) so callsign repair works
even when Stratux GDL 90 is offline or aircraft on a shared CTAF lack ADS-B Out.
Requires ``min_hits >= 2`` separate utterances before promoting a heard tail
so a single noisy ASR mishearing cannot poison later callsigns.
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass

from atcaption_daemon import shared

__all__ = ["SessionCallsignMemory"]


@dataclass
class _Entry:
    tail: str
    last_seen: float
    hits: int


class SessionCallsignMemory:
    """Thread-safe 3–5 min rolling cache of repeated finalized callsigns."""

    def __init__(
        self,
        *,
        ttl_sec: float = 300.0,
        min_hits: int = 2,
        max_entries: int = 20,
        src_dir: str | None = None,
    ) -> None:
        self._ttl_sec = max(1.0, float(ttl_sec))
        self._min_hits = max(1, int(min_hits))
        self._max_entries = max(1, int(max_entries))
        self._src_dir = src_dir
        self._lock = threading.RLock()
        self._entries: dict[str, _Entry] = {}

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()

    def _prune(self, now_sec: float) -> None:
        expired = [k for k, v in self._entries.items() if (now_sec - v.last_seen) > self._ttl_sec]
        for k in expired:
            del self._entries[k]

    def active_tails(self, now: float | None = None) -> tuple[str, ...]:
        now_sec = time.monotonic() if now is None else float(now)
        with self._lock:
            self._prune(now_sec)
            eligible = [e for e in self._entries.values() if e.hits >= self._min_hits]
            eligible.sort(key=lambda e: (e.last_seen, e.hits), reverse=True)
            return tuple(e.tail for e in eligible[: self._max_entries])

    def observe(self, text: str, now: float | None = None) -> tuple[str, ...]:
        if not text:
            return ()
        pp_mod = shared.postprocess_module(self._src_dir)
        extractor = getattr(pp_mod, "extract_high_confidence_n_tails", None)
        if extractor is None:
            return ()
        found = extractor(text)
        now_sec = time.monotonic() if now is None else float(now)
        with self._lock:
            self._prune(now_sec)
            recorded: list[str] = []
            # Deduplicate within a single utterance so one sentence never counts as 2 hits.
            for tail in dict.fromkeys(found):
                cur = self._entries.get(tail)
                if cur is None:
                    self._entries[tail] = _Entry(tail=tail, last_seen=now_sec, hits=1)
                else:
                    cur.last_seen = now_sec
                    cur.hits += 1
                recorded.append(tail)
            return tuple(recorded)
