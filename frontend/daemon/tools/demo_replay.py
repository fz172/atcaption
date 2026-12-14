#!/usr/bin/env python3
"""Manual smoke test for the P1.1+P1.2 pipeline: WAV → AudioSource → EnergyGate.

Streams one or more WAV files through the exact code path the daemon will use
(file-replay source → 30 ms frames → energy gate) and prints every gated
utterance the way the daemon would segment a live transmission.

Usage (from the repo root):

    uv run --project frontend/daemon python frontend/daemon/tools/demo_replay.py
    uv run --project frontend/daemon python frontend/daemon/tools/demo_replay.py \\
        some_clip.wav another.wav --pacing 1.0 --threshold 0.03

Options:
    --pacing N         N× real time; omit for fast-as-possible (default: fast)
    --threshold F      gate squelch, normalized RMS 0..1 (default 0.0063)
    --min-speech-ms N  consecutive voiced frames required to open (default 400)
    --hangover-ms N    trailing silence before close (default 400)
    --squelch-demo     raise the threshold mid-stream to demo the live
                       set_squelch path (the UI's squelch setting)
"""

from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

# Bootstrap: allow direct execution (`./demo_replay.py`) with any system
# python3 ≥ 3.11 by putting the package's src/ on the path. Under
# `uv run --project frontend/daemon python ...` the package is already
# importable and this insert is a harmless no-op duplicate.
_SRC = Path(__file__).resolve().parents[1] / "src"
if _SRC.is_dir() and str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from atcaption_daemon.audio import FileReplaySource  # noqa: E402
from atcaption_daemon.audio.gate import EnergyGate  # noqa: E402

REPO_ROOT = Path(__file__).resolve().parents[3]
DEFAULT_WAV = (
    REPO_ROOT
    / "releases/atc_lora_dataset_v7/test/05b_MzeroA_IFR_demo_enroute_and_arrival_6_00_0013.wav"
)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("wavs", nargs="*", type=Path, default=[DEFAULT_WAV], help="WAV file(s); default: v7 test clip")
    ap.add_argument("--pacing", type=float, default=None, help="1.0 = real time; omit = fast")
    ap.add_argument("--threshold", type=float, default=0.0063)
    ap.add_argument("--min-speech-ms", type=int, default=400)
    ap.add_argument("--hangover-ms", type=int, default=400)
    ap.add_argument("--squelch-demo", action="store_true")
    args = ap.parse_args(argv)

    src = FileReplaySource(args.wavs, pacing=args.pacing)
    gate = EnergyGate(
        threshold=args.threshold,
        min_speech_ms=args.min_speech_ms,
        hangover_ms=args.hangover_ms,
    )

    print(f"source  : {src.describe()}")
    print(f"duration: {src.total_duration_sec:.2f}s")
    print(
        f"gate    : threshold={gate.threshold} min_speech={args.min_speech_ms}ms "
        f"hangover={args.hangover_ms}ms pre_roll=150ms"
    )
    print("-" * 72)

    t0 = time.monotonic()
    n_frames = 0
    n_utter = 0
    for i, frame in enumerate(src.frames()):
        n_frames += 1
        if args.squelch_demo and i == 60:
            gate.set_threshold(min(0.9, args.threshold * 20))
            print(f"  [demo @ frame {i}] squelch raised → threshold={gate.threshold:.3f}")
        for seg in gate.push(frame):
            n_utter += 1
            print(
                f"  utterance {n_utter}: start={seg.start_sec:7.2f}s  "
                f"duration={seg.duration_sec:5.2f}s  peak_rms={seg.peak_rms:.3f}  "
                f"voiced_frames={seg.voiced_frames}"
            )
    tail = gate.flush()
    if tail is not None:
        n_utter += 1
        print(
            f"  utterance {n_utter} (flushed at end): start={tail.start_sec:7.2f}s  "
            f"duration={tail.duration_sec:5.2f}s  peak_rms={tail.peak_rms:.3f}  "
            f"voiced_frames={tail.voiced_frames}"
        )
    wall = time.monotonic() - t0
    speed = src.total_duration_sec / wall if wall > 0 else float("inf")

    print("-" * 72)
    print(f"done: {n_frames} frames · {n_utter} utterance(s) · wall {wall:.2f}s ({speed:.1f}× audio speed)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
