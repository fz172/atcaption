#!/usr/bin/env python3
"""Soak harness (task P4.4 / §10) — sustained multi-hour daemon session.

Launches ``dev.sh --no-ui --loop`` (continuous file replay) with a paced
GDL 90 ADS-B trace replay (traffic churn), then runs for ``--hours``:

* a **client thread** on the daemon socket (the same IPC surface the UI
  uses): counts transcript/status events, polls ``get_state`` every 30 s,
  and asserts the daemon's message buffer stays within ``MESSAGE_BUFFER_N``;
* a **sampler thread** every 60 s: daemon + crispasr-child RSS, thread
  count, log size, event counters, queue/gdl90/buffer state (appended to
  ``--samples-out`` line-by-line, so an early stop loses nothing);
* a **mid-session resilience probe** at T/2: SIGTERMs the crispasr server
  child and measures the supervised supervisor's respawn + recovery.

Ends early (with a full summary) when ``--finalize-file`` appears — e.g.
``touch /tmp/soak_finalize`` — or on ``--hours`` elapse. Writes the JSON
summary to ``--out`` and prints it.

Usage::

    uv run --project frontend/daemon python frontend/tools/soak_session.py \
        --hours 4 --adsb /path/to/adsb_traces.json

Pure stdlib beyond the daemon package's own IPC contract.
"""

from __future__ import annotations

import argparse
import json
import os
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "frontend/daemon/src"))
from atcaption_daemon.ipc import contract  # noqa: E402
from atcaption_daemon.runtime import MESSAGE_BUFFER_N  # noqa: E402

SAMPLE_EVERY = 60.0
STATE_EVERY = 30.0

samples: list[dict] = []
events = {"partial": 0, "final": 0, "status": 0, "other": 0}
state_seen: dict = {}
errors: list[str] = []
recovery: dict = {"killed_at": None, "new_server_at": None, "next_final_ms": None}
stop = threading.Event()
t_start = time.monotonic()
SOCK_DIR = Path(os.environ.get("TMPDIR", "/tmp")) / "atcaption-dev"
SOCKET = SOCK_DIR / "daemon.sock"
DEV_LOG = SOCK_DIR / "daemon.log"


def now() -> float:
    return time.monotonic() - t_start


def pgrep(pattern: str) -> list[int]:
    out = subprocess.run(["pgrep", "-f", pattern], capture_output=True, text=True).stdout
    return [int(p) for p in out.split()]


def rss_mb(pid: int) -> float:
    if not pid:
        return 0.0
    out = subprocess.run(["ps", "-o", "rss=", "-p", str(pid)], capture_output=True, text=True)
    try:
        return round(int(out.stdout.strip()) / 1024.0, 1)
    except ValueError:
        return 0.0


def nthreads(pid: int) -> int:
    if not pid:
        return 0
    out = subprocess.run(["ps", "-M", str(pid)], capture_output=True, text=True)
    return max(0, len(out.stdout.strip().splitlines()) - 1)


def client_thread() -> None:
    while not stop.is_set():
        try:
            s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            s.connect(str(SOCKET))
            s.settimeout(2.0)
            last_state = 0.0
            while not stop.is_set():
                if now() - last_state >= STATE_EVERY:
                    s.sendall((contract.encode_frame(contract.GetState()) + "\n").encode())
                    last_state = now()
                try:
                    line = s.recv(65536)
                except socket.timeout:
                    continue
                if not line:
                    break
                for raw in line.split(b"\n"):
                    if not raw.strip():
                        continue
                    try:
                        frame = contract.decode_line(raw)
                    except Exception as exc:  # noqa: BLE001
                        errors.append(f"decode: {exc}")
                        continue
                    ftype = getattr(frame, "TYPE", None) or getattr(frame, "type", "?")
                    if ftype == "state":
                        d = frame.to_dict() if hasattr(frame, "to_dict") else vars(frame)
                        state_seen.update(
                            queue_depth=d.get("queue_depth"),
                            queue_dropped=d.get("queue_dropped"),
                            gdl90_available=d.get("gdl90_available"),
                            gdl90_traffic_count=d.get("gdl90_traffic_count"),
                            messages=len(d.get("messages") or []),
                        )
                        if state_seen.get("messages", 0) > MESSAGE_BUFFER_N:
                            errors.append(f"message buffer over cap: {state_seen['messages']}")
                        continue
                    key = {
                        "transcript.partial": "partial",
                        "transcript.final": "final",
                        "status": "status",
                    }.get(ftype, "other")
                    if key in events:
                        events[key] += 1
                        if (
                            key == "final"
                            and recovery["killed_at"] is not None
                            and recovery["next_final_ms"] is None
                        ):
                            recovery["next_final_ms"] = round((now() - recovery["killed_at"]) * 1000)
            s.close()
        except OSError as exc:
            errors.append(f"client reconnect: {exc}")
            stop.wait(2.0)


def sampler_thread(samples_out: Path) -> None:
    out = open(samples_out, "w", encoding="utf-8")
    while now() < DURATION and not stop.is_set():
        daemon = pgrep("atcaption.daemon")
        server = pgrep("crispasr --server")
        sample = {
            "t_s": round(now(), 1),
            "daemon_rss_mb": rss_mb(daemon[0]) if daemon else 0.0,
            "server_rss_mb": rss_mb(server[0]) if server else 0.0,
            "daemon_threads": nthreads(daemon[0]) if daemon else 0,
            "daemon_log_kb": round(DEV_LOG.stat().st_size / 1024.0, 1) if DEV_LOG.exists() else 0.0,
            **dict(events),
            **state_seen,
        }
        samples.append(sample)
        line = json.dumps(sample)
        out.write(line + "\n")
        out.flush()
        print(f"[soak] t={sample['t_s']}s {line}", flush=True)
        stop.wait(SAMPLE_EVERY)
    out.close()


DURATION = 4 * 3600.0  # set by main() from --hours before threads start


def main() -> int:
    global DURATION
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--hours", type=float, default=4.0)
    ap.add_argument("--adsb", default=None, help="ADS-B JSON trace for paced GDL 90 churn")
    ap.add_argument("--adsb-start-utc", default=None)
    ap.add_argument("--samples-out", type=Path, default=Path("/tmp/soak_samples.jsonl"))
    ap.add_argument("--out", type=Path, default=Path("/tmp/soak_results.json"))
    ap.add_argument(
        "--finalize-file",
        type=Path,
        default=None,
        help="touch this file to end the soak early with a full summary",
    )
    args = ap.parse_args()
    DURATION = args.hours * 3600.0

    dev_args = [
        str(REPO / "dev.sh"), "--no-ui", "--no-audio", "--loop", "--pacing", "1.0",
    ]
    if args.adsb:
        dev_args += ["--adsb", args.adsb]
        if args.adsb_start_utc:
            dev_args += ["--adsb-start-utc", args.adsb_start_utc]
    dev = subprocess.Popen(
        dev_args, cwd=REPO, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    print(f"[soak] dev.sh pid {dev.pid}, {args.hours} h — waiting for socket…", flush=True)
    deadline = now() + 180
    while not SOCKET.exists() and now() < deadline:
        stop.wait(1.0)
    if not SOCKET.exists():
        print("[soak] FATAL: socket never appeared")
        return 2

    threads = [
        threading.Thread(target=client_thread, daemon=True),
        threading.Thread(target=sampler_thread, args=(args.samples_out,), daemon=True),
    ]
    for t in threads:
        t.start()

    probe_at = DURATION / 2
    while now() < probe_at and not stop.is_set():
        stop.wait(5.0)
    if now() >= probe_at and not stop.is_set():
        server = pgrep("crispasr --server")
        if server:
            recovery["killed_at"] = round(now(), 1)
            os.kill(server[0], 15)  # SIGTERM — supervisor must respawn
            print(f"[soak] t={recovery['killed_at']}s: SIGTERM to crispasr child {server[0]}", flush=True)
            deadline = now() + 120
            while now() < deadline and recovery["new_server_at"] is None:
                new = [p for p in pgrep("crispasr --server") if p not in server]
                if new:
                    recovery["new_server_at"] = round(now(), 1)
                stop.wait(1.0)
            print(f"[soak] supervisor respawn: {recovery['new_server_at']}", flush=True)

    # Wait for --hours OR a finalize sentinel (early stop keeps the full summary).
    while now() < DURATION and not stop.is_set():
        if args.finalize_file and args.finalize_file.exists():
            print(f"[soak] finalize sentinel at t={now():.0f}s — wrapping up", flush=True)
            break
        stop.wait(5.0)
    stop.set()
    for t in threads:
        t.join(timeout=5.0)
    dev.terminate()
    try:
        dev.wait(timeout=15)
    except subprocess.TimeoutExpired:
        dev.kill()

    rss = [s["daemon_rss_mb"] for s in samples if s["daemon_rss_mb"]]
    srv = [s["server_rss_mb"] for s in samples if s["server_rss_mb"]]
    summary = {
        "hours": args.hours,
        "elapsed_s": round(now(), 1),
        "samples": len(samples),
        "events": dict(events),
        "daemon_rss_mb": {"min": min(rss) if rss else None, "max": max(rss) if rss else None},
        "server_rss_mb": {"min": min(srv) if srv else None, "max": max(srv) if srv else None},
        "daemon_threads_max": max((s["daemon_threads"] for s in samples), default=0),
        "max_messages_buffered": max((s.get("messages") or 0) for s in samples),
        "message_buffer_cap": MESSAGE_BUFFER_N,
        "max_queue_dropped_seen": max((s.get("queue_dropped") or 0) for s in samples),
        "gdl90_seen": {
            "available_true": sum(1 for s in samples if s.get("gdl90_available")),
            "traffic_count_max": max((s.get("gdl90_traffic_count") or 0) for s in samples),
        },
        "recovery": recovery,
        "errors": errors[:20],
        "error_count": len(errors),
    }
    args.out.write_text(json.dumps(summary, indent=1), encoding="utf-8")
    print(json.dumps(summary, indent=1), flush=True)
    return 0 if not errors else 1


if __name__ == "__main__":
    raise SystemExit(main())