#!/usr/bin/env python3
"""Live smoke test for P1.3 + P1.4 against the REAL crispasr binary.

Exercises the full daemon-side STT path on this machine (macOS Metal or
Linux CPU — wherever you run it):

1. **Supervisor** spawns ``crispasr --server -m model -l en --port <free>``
   and blocks until ``/health`` is ok → prints ready-to-transcribe timing
   (P1.3 done-when: "ready-to-transcribe logged with timing").
2. **Backend** transcribes a corpus clip twice via ``POST /inference``
   (per-request hotwords, ``beam_size=1`` explicit) → prints per-request
   latency; the second request being fast demonstrates *no model reload*
   (P1.4 done-when).
3. **kill -9 recovery**: SIGKILLs the server child mid-session, pokes the
   supervisor, and waits for automatic recovery + a successful re-transcribe
   (P1.3 done-when: "kill -9 … recovers automatically without daemon restart").
4. **CLI parity spot check**: runs the vendored CLI in batch mode on the same
   clip and compares transcripts (P1.4 done-when: "matching vendored CLI
   batch output on spot checks").

Usage (from anywhere; runs under any python3 ≥ 3.11 or the uv venv):

    ./frontend/daemon/tools/demo_server.py
    ./frontend/daemon/tools/demo_server.py --skip-kill9 --skip-cli
    ./frontend/daemon/tools/demo_server.py --clip path/to/other.wav

Note: each phase that loads the model takes ~10–60 s depending on the
machine and page cache; the whole run is a few minutes at worst.
"""

from __future__ import annotations

import argparse
import logging
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

# Bootstrap: direct execution with any system python3 ≥ 3.11.
_SRC = Path(__file__).resolve().parents[1] / "src"
if _SRC.is_dir() and str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from atcaption_daemon.audio.wav_io import load_pcm16k_mono  # noqa: E402
from atcaption_daemon.stt import (  # noqa: E402
    CrispAsrServerSupervisor,
    ServerSpec,
    ServerTranscriber,
)

REPO_ROOT = Path(__file__).resolve().parents[3]
DEFAULT_CLIP = (
    REPO_ROOT
    / "releases/atc_lora_dataset_v7/test/05b_MzeroA_IFR_demo_enroute_and_arrival_6_00_0013.wav"
)
DEFAULT_BINARY = REPO_ROOT / "models/crispasr/crispasr"
DEFAULT_MODEL = REPO_ROOT / "releases/model/model-q8_0.gguf"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--binary", type=Path, default=DEFAULT_BINARY, help="crispasr binary")
    ap.add_argument("--model", type=Path, default=DEFAULT_MODEL, help="model GGUF (v7)")
    ap.add_argument("--clip", type=Path, default=DEFAULT_CLIP, help="fixture WAV to transcribe")
    ap.add_argument("--hotwords", default="clearline,downwind,final", help="comma-separated hotwords")
    ap.add_argument("--hotwords-boost", type=float, default=1.5)
    ap.add_argument("--skip-kill9", action="store_true", help="skip the crash-recovery phase")
    ap.add_argument("--skip-cli", action="store_true", help="skip the CLI batch parity check")
    args = ap.parse_args(argv)

    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")

    for p, label in ((args.binary, "binary"), (args.model, "model"), (args.clip, "clip")):
        if not p.is_file():
            print(f"ERROR: {label} not found: {p}", file=sys.stderr)
            return 2

    pcm = load_pcm16k_mono(args.clip)
    hotwords = [h for h in args.hotwords.split(",") if h.strip()]
    print(f"clip    : {args.clip.name} ({len(pcm) / 32000:.2f}s @ 16 kHz mono)")
    print(f"hotwords: {hotwords} (boost {args.hotwords_boost})")
    print("=" * 72)

    # -- 1. supervisor: spawn → ready ------------------------------------------------
    spec = ServerSpec(binary=args.binary, model=args.model)
    sup = CrispAsrServerSupervisor(spec)
    t0 = time.monotonic()
    sup.start()
    wall = time.monotonic() - t0
    print(f"[1] supervisor ready-to-transcribe in {wall:.2f}s "
          f"(internal measure {sup.startup_sec:.2f}s), pid {sup.pid}, {sup.base_url}")

    rc = 0
    try:
        tr = ServerTranscriber(sup.base_url)

        # -- 2. two requests: latency + no-reload demonstration ----------------------
        r1 = tr.transcribe(pcm, hotwords=hotwords, hotwords_boost=args.hotwords_boost)
        print(f"[2a] request 1: {r1.latency_sec:.3f}s → {r1.text!r}")
        r2 = tr.transcribe(pcm, hotwords=hotwords, hotwords_boost=args.hotwords_boost)
        print(f"[2b] request 2: {r2.latency_sec:.3f}s → {r2.text!r}")
        if r1.text == r2.text:
            print(f"     consistent; request 2 was {r1.latency_sec / max(r2.latency_sec, 1e-9):.1f}× "
                  f"faster → model stayed resident (no reload)")
        else:
            print("     WARNING: texts differ between identical requests!", file=sys.stderr)
            rc = 1

        # -- 3. kill -9 mid-session → automatic recovery -----------------------------
        if not args.skip_kill9:
            victim = sup.pid
            os.kill(victim, signal.SIGKILL)
            print(f"[3] SIGKILL'd server pid {victim}; poking supervisor…")
            sup.poke()
            # NOTE: state stays "ready" until the watchdog notices — wait for
            # a *different* child pid, not merely the ready state.
            ok = sup.wait_ready(timeout=180, since_pid=victim)
            if not ok or sup.pid == victim:
                print("     FAILED: did not recover within 180s", file=sys.stderr)
                return 1
            print(f"     recovered (restart #{sup.restart_count}, new pid {sup.pid})")
            r3 = tr.transcribe(pcm, hotwords=hotwords, hotwords_boost=args.hotwords_boost)
            ok = r3.text == r1.text
            print(f"     post-recovery transcribe ({r3.latency_sec:.3f}s): "
                  f"{'matches' if ok else 'DIFFERS from'} pre-crash output")
            if not ok:
                rc = 1

        # -- 4. CLI batch parity spot check -------------------------------------------
        if not args.skip_cli:
            t0 = time.monotonic()
            proc = subprocess.run(
                [str(args.binary), "-m", str(args.model), "-l", "en",
                 "-np", "-nt", str(args.clip)],
                capture_output=True, text=True, timeout=600,
            )
            cli_text = proc.stdout.strip()
            print(f"[4] CLI batch ({time.monotonic() - t0:.1f}s incl. model load):")
            print(f"     server: {r1.text!r}")
            print(f"     cli   : {cli_text!r}")
            if cli_text == r1.text.strip():
                print("     → identical ✓")
            else:
                print("     → texts differ (spot-check mismatch — investigate)", file=sys.stderr)
                rc = 1
    finally:
        sup.stop()
        print("=" * 72)
        print("supervisor stopped cleanly.")
    return rc


if __name__ == "__main__":
    sys.exit(main())
