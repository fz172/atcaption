"""Per-utterance latency collection + §6.4 reporting (REQUIREMENTS P2.2, §11.2).

§11.2 asks for "a per-utterance latency report (gate-open → first partial →
final) … how the §6.4 targets get measured on the dev machine before any Pi
is involved — including the §6.1 model-residency overhead".

**Honest measurement note:** CrispASR server mode decodes a whole gated clip
per request — there are no streaming partials in the current architecture, so
the "first partial" leg is reported as N/A (a streaming-decode design is a §6
decision, not something this report invents). What IS measured, per utterance:

=============== =========================================================
``gate_ms``       gate-open → gate-close (detection: hangover + trailing
                  silence; the gate's own timing, ~400 ms by default)
``queue_ms``      submit → worker pickup (inference queue dwell)
``inference_ms``  wall around the ``/inference`` HTTP call (the §6.4
                  per-request timing hook — ``TranscriptionResult.latency_sec``)
``e2e_ms``        submit → final — **this is §6.4's "final transcript after
                  end of a transmission"** (submit ≈ gate-close)
``open_to_final_ms`` gate-open → final (whole perceived detection→text time)
``decode_x_rt``   audio seconds per inference second (>1 = faster than real
                  time; the model-residency/step-graph-cache effect shows up
                  as the FIRST utterance of each length bucket decoding
                  slower than the median)
=============== =========================================================

:mod:`atcaption_daemon.runtime` records rows into a :class:`LatencyCollector`
when one is attached (opt-in; zero overhead when ``None``). The harness dumps
the rows as JSONL and prints the summary with the §6.4 comparison.

**Pacing honesty:** the wall-clock legs (e2e, gate timing, §6.4 verdict) are
only representative at real-time pacing (≤ 1×) — batch/fast pacing lets the
inference queue accumulate replay backlog and compresses the gate's wall
time. :func:`format_summary_section` therefore prints the pace-independent
legs (inference, decode rate, residency) always, and the e2e/gate/verdict
block only at real-time pacing (an explicit N/A note otherwise).

Pure stdlib — §12.4.
"""

from __future__ import annotations

import json
import math
import threading
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Iterable, Sequence

__all__ = [
    "LatencyCollector",
    "LatencyRow",
    "TARGET_FINAL_AFTER_END_SEC",
    "TARGET_UI_EVENT_DISPLAY_MS",
    "percentile",
    "format_summary_section",
]

#: §6.4 — "Final transcript after end of a 5 s transmission": ≤ ~4 s on Pi 5
#: CPU (projected 2–4 s per 5 s clip, PRD §4.3.1 — **unverified on hardware**).
TARGET_FINAL_AFTER_END_SEC = 4.0

#: §6.4 — UI event → display < 100 ms. Flutter-side (P3); the daemon report
#: records it as out-of-scope rather than pretending to measure it.
TARGET_UI_EVENT_DISPLAY_MS = 100


@dataclass(frozen=True, slots=True)
class LatencyRow:
    """One utterance's latency record (JSONL-shaped; ``None`` = not measurable)."""

    id: str
    utc_start: str
    audio_sec: float
    gate_ms: float | None = None
    queue_ms: float | None = None
    inference_ms: float | None = None
    e2e_ms: float = 0.0
    open_to_final_ms: float | None = None
    decode_x_rt: float | None = None


def _pct_sorted(sorted_vals: Sequence[float], p: float) -> float:
    """Nearest-rank percentile over a non-empty sorted sequence."""
    if p <= 0:
        return sorted_vals[0]
    if p >= 100:
        return sorted_vals[-1]
    rank = math.ceil(p / 100.0 * len(sorted_vals))
    return sorted_vals[max(0, min(rank, len(sorted_vals)) - 1)]


def percentile(values: Sequence[float], p: float) -> float | None:
    """Nearest-rank percentile (None on empty input). p in [0, 100]."""
    vals = sorted(v for v in values if v is not None and math.isfinite(v))
    if not vals:
        return None
    return _pct_sorted(vals, p)


def _stats(values: Iterable[float | None]) -> dict[str, float | None]:
    vals = sorted(v for v in values if v is not None and math.isfinite(v))
    if not vals:
        return {"min": None, "p50": None, "p90": None, "max": None}
    return {
        "min": round(vals[0], 1),
        "p50": round(_pct_sorted(vals, 50), 1),
        "p90": round(_pct_sorted(vals, 90), 1),
        "max": round(vals[-1], 1),
    }


class LatencyCollector:
    """Thread-safe per-utterance latency rows (runtime worker is the writer)."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._rows: list[LatencyRow] = []

    def record(self, row: LatencyRow) -> None:
        with self._lock:
            self._rows.append(row)

    @property
    def rows(self) -> list[LatencyRow]:
        with self._lock:
            return list(self._rows)

    def __len__(self) -> int:
        with self._lock:
            return len(self._rows)

    def dump_jsonl(self, path: Path | str) -> int:
        rows = self.rows
        p = Path(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        with p.open("w", encoding="utf-8") as fh:
            for row in rows:
                fh.write(json.dumps(asdict(row), ensure_ascii=False) + "\n")
        return len(rows)

    def summary(self) -> dict[str, Any]:
        """Run-level statistics for the report (dev baseline, §6.4 comparison)."""
        rows = self.rows
        if not rows:
            return {"n": 0}
        decode = [r.decode_x_rt for r in rows if r.decode_x_rt is not None]
        e2e = [r.e2e_ms for r in rows]
        inf = [r.inference_ms for r in rows if r.inference_ms is not None]
        e2e_stats = _stats(e2e)
        inf_stats = _stats(inf)
        return {
            "n": len(rows),
            "audio_sec_total": round(sum(r.audio_sec for r in rows), 1),
            "gate_ms": _stats(r.gate_ms for r in rows),
            "queue_ms": _stats(r.queue_ms for r in rows),
            "inference_ms": inf_stats,
            "e2e_ms": e2e_stats,
            "open_to_final_ms": _stats(r.open_to_final_ms for r in rows),
            "decode_x_rt_p50": round(percentile(decode, 50), 1) if decode else None,
            # §6.1 model-residency overhead: the first utterance pays the
            # step-graph-cache build for its length bucket; compare to median.
            # Inference-based (not e2e): e2e inverts under batch-pacing queue
            # backlog, inference wall time is pace-independent.
            "first_e2e_ms": round(e2e[0], 1) if e2e else None,
            "median_e2e_ms": e2e_stats["p50"],
            "first_inference_ms": round(inf[0], 1) if inf else None,
            "median_inference_ms": inf_stats["p50"],
        }


def _pace_label(pacing: float | None) -> str:
    return "fast" if pacing is None or pacing == 0 else f"{pacing:g}x"


def _ms(v: float | None) -> str:
    return f"{v:.0f}" if v is not None else "—"


def format_summary_section(summary: dict[str, Any], *, pacing: float | None = None) -> list[str]:
    """Human-readable §6.4 comparison block for the harness summary.

    ``pacing`` is the harness pacing factor (``None`` = batch/fast). The
    wall-clock legs (e2e, gate, §6.4 verdict) are only honest when capture
    keeps up with real time (pacing ≤ 1×): faster pacing lets the inference
    queue accumulate replay backlog (e2e inflates with queue dwell) and
    compresses the gate's wall time. Batch runs therefore get the
    pace-independent legs (inference, decode rate, residency) plus an
    explicit N/A verdict instead of misleading numbers.
    """
    if not summary or summary.get("n", 0) == 0:
        return ["  latency    : (no utterances recorded)"]
    realtime = pacing is not None and 0.0 < pacing <= 1.0
    lines = [f"  latency    : {summary['n']} utterance(s) @ {_pace_label(pacing)}"]
    inf = summary["inference_ms"]
    dec = summary.get("decode_x_rt_p50")
    if inf["p50"] is not None:
        lines.append(
            f"    inference (/inference wall): p50 {_ms(inf['p50'])} / p90 {_ms(inf['p90'])} ms"
            + (f" | decode ×{dec:.0f} realtime" if dec else "")
        )
    # Residency (§6.1): the first inference pays the step-graph-cache build.
    # Inference wall time is pace-independent, so this leg is honest at any
    # pacing (e2e-based residency inverts under batch backlog — don't use it).
    fi, mi = summary.get("first_inference_ms"), summary.get("median_inference_ms")
    if fi is not None and mi is not None:
        lines.append(
            f"    residency (§6.1): first-utterance inference {_ms(fi)} ms "
            f"vs median {_ms(mi)} ms (step-graph cache warm-up shows here)"
        )
    if realtime:
        e2e = summary["e2e_ms"]
        lines += [
            "    e2e (submit→final, §6.4 'after end of transmission'):",
            f"      min {_ms(e2e['min'])} / p50 {_ms(e2e['p50'])} / p90 {_ms(e2e['p90'])}"
            f" / max {_ms(e2e['max'])} ms",
            f"    gate (open→close): p50 {_ms(summary['gate_ms']['p50'])} ms | queue dwell: p50 "
            f"{_ms(summary['queue_ms']['p50'])} ms | gate-open→final: p50 "
            f"{_ms(summary['open_to_final_ms']['p50'])} ms",
        ]
        # §6.4 targets — computed and compared (done-when).
        target_ms = TARGET_FINAL_AFTER_END_SEC * 1000
        p90 = e2e["p90"]
        if p90 is None:
            lines.append("    §6.4 final-after-end: N/A (no finite e2e samples)")
        else:
            verdict = "within" if p90 <= target_ms else "ABOVE"
            lines.append(
                f"    §6.4 final-after-end: target ≤ {TARGET_FINAL_AFTER_END_SEC:.0f} s (Pi 5 CPU, projected — "
                f"hardware-unverified) | dev p90 {p90 / 1000:.2f} s → {verdict} target (dev-machine baseline)"
            )
    else:
        lines.append(
            f"    §6.4 final-after-end: N/A at {_pace_label(pacing)} pacing — e2e carries queue dwell"
            " and gate wall time is compressed; rerun with --pacing 1.0 for a wall-clock baseline"
        )
    lines += [
        "    §6.4 partial cadence: N/A — server mode has no streaming partials (gate-close→final only)",
        f"    §6.4 UI event→display < {TARGET_UI_EVENT_DISPLAY_MS} ms: Flutter side (P3), out of scope here",
    ]
    return lines
