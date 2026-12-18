#!/usr/bin/env python3
"""Replay recorded ADS-B JSON traces as paced GDL 90 UDP packets (dev tool).

Reads the trace JSON format produced alongside flight audio recordings
(``center``, ``utc_start``, ``aircraft: [{icao, reg, flights, points}]``) and
streams HDLC/CRC-16 GDL 90 ``0x00`` Heartbeat, ``0x0A`` Ownship, and ``0x14``
Traffic Report datagrams at ``--pacing`` real-time speed.

Pure stdlib (§12.4); imports codecs directly from :mod:`atcaption_daemon.gdl90`.
"""

from __future__ import annotations

import argparse
import bisect
from dataclasses import dataclass
from datetime import datetime, timezone
import json
import math
from pathlib import Path
import signal
import socket
import sys
import threading
import time
from typing import Any

from atcaption_daemon.gdl90 import (
    DEFAULT_GDL90_HOST,
    DEFAULT_GDL90_PORT,
    MSG_OWNSHIP,
    MSG_TRAFFIC,
    encode_frame,
    encode_heartbeat,
    encode_report,
    parse_gdl90_addr,
)


@dataclass(frozen=True, slots=True)
class AircraftTrack:
    icao: str
    callsign: str
    epochs: tuple[float, ...]
    lats: tuple[float, ...]
    lons: tuple[float, ...]
    alts: tuple[int | None, ...]

    def sample_at(self, t_epoch: float, *, max_age_sec: float = 60.0) -> tuple[float, float, int | None] | None:
        idx = bisect.bisect_right(self.epochs, t_epoch) - 1
        if idx < 0:
            return None
        if (t_epoch - self.epochs[idx]) > max_age_sec:
            return None
        return self.lats[idx], self.lons[idx], self.alts[idx]


def parse_utc_epoch(raw: str) -> float:
    s = raw.strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    dt = datetime.fromisoformat(s)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def _pick_callsign(ac: dict[str, Any]) -> str:
    flights = ac.get("flights") or ()
    for item in flights:
        if isinstance(item, str) and item.strip():
            return item.strip().upper()[:8]
    reg = ac.get("reg")
    if isinstance(reg, str) and reg.strip():
        return reg.strip().upper()[:8]
    return ""


def _clean_icao(raw: Any, fallback_idx: int) -> str:
    if isinstance(raw, str):
        hex_chars = "".join(ch for ch in raw.strip().upper() if ch in "0123456789ABCDEF")
        if hex_chars:
            return hex_chars.rjust(6, "0")[:6]
    return f"A{fallback_idx:05X}"[-6:]


def load_adsb_trace(
    path: Path,
    *,
    start_utc: str | None = None,
    ownship_callsign: str | None = None,
) -> tuple[float, float, tuple[float, float], AircraftTrack | None, list[AircraftTrack]]:
    doc = json.loads(path.read_text(encoding="utf-8"))
    start_iso = start_utc or doc.get("utc_start")
    if not isinstance(start_iso, str) or not start_iso.strip():
        raise ValueError("ADS-B trace missing utc_start; pass --start-utc")
    t_start = parse_utc_epoch(start_iso)

    center_raw = doc.get("center") or {}
    center = (float(center_raw.get("lat", 0.0)), float(center_raw.get("lon", 0.0)))

    own_target = (ownship_callsign or "").strip().upper()
    own_track: AircraftTrack | None = None
    tracks: list[AircraftTrack] = []

    max_epoch = t_start + 60.0
    for idx, ac in enumerate(doc.get("aircraft") or ()):
        cs = _pick_callsign(ac)
        if not cs:
            continue
        pts: list[tuple[float, float, float, int | None]] = []
        for pt in ac.get("points") or ():
            if len(pt) < 3:
                continue
            try:
                t, lat, lon = float(pt[0]), float(pt[1]), float(pt[2])
            except (TypeError, ValueError):
                continue  # fail-open: unpositionable points are skipped (§8)
            alt: int | None = None
            if len(pt) > 3 and pt[3] is not None:
                try:
                    alt = int(round(float(pt[3])))
                except (TypeError, ValueError):
                    pass  # fail-open: e.g. 'ground' — position still valid
            pts.append((t, lat, lon, alt))
        if not pts:
            continue
        pts.sort(key=lambda p: p[0])
        epochs = tuple(p[0] for p in pts)
        max_epoch = max(max_epoch, epochs[-1])
        lats = tuple(p[1] for p in pts)
        lons = tuple(p[2] for p in pts)
        alts = tuple(p[3] for p in pts)
        track = AircraftTrack(
            icao=_clean_icao(ac.get("icao"), idx),
            callsign=cs,
            epochs=epochs,
            lats=lats,
            lons=lons,
            alts=alts,
        )
        if own_target and cs == own_target and own_track is None:
            own_track = track
        else:
            tracks.append(track)

    end_iso = doc.get("utc_end")
    t_end = parse_utc_epoch(end_iso) if isinstance(end_iso, str) and end_iso.strip() else max_epoch
    if t_end <= t_start:
        t_end = max_epoch
    return t_start, t_end, center, own_track, tracks


def stream_adsb_trace(
    *,
    adsb_path: Path,
    addr: tuple[str, int],
    pacing: float = 1.0,
    start_utc: str | None = None,
    ownship_callsign: str | None = None,
    loop: bool = False,
    duration_sec: float | None = None,
    stop_event: threading.Event | None = None,
) -> int:
    if not math.isfinite(pacing) or pacing <= 0.0:
        raise ValueError(f"--pacing must be finite and > 0, got {pacing}")

    t_start, t_end, center, own_track, tracks = load_adsb_trace(
        adsb_path, start_utc=start_utc, ownship_callsign=ownship_callsign
    )
    span_sec = max(1.0, t_end - t_start)
    if duration_sec is not None and duration_sec > 0:
        span_sec = min(span_sec, float(duration_sec))

    stop = stop_event or threading.Event()
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sent_packets = 0
    try:
        while not stop.is_set():
            wall_t0 = time.monotonic()
            n_ticks = max(1, int(math.ceil(span_sec)))
            for tick in range(n_ticks):
                if stop.is_set():
                    break
                target_wall = wall_t0 + (tick / pacing)
                wait_s = target_wall - time.monotonic()
                if wait_s > 0.0:
                    if stop.wait(wait_s):
                        break

                sim_epoch = t_start + tick
                chunks = [
                    encode_frame(
                        encode_heartbeat(
                            gps_valid=True,
                            utc_ok=True,
                            timestamp_sec=int(sim_epoch) % 86400,
                        )
                    )
                ]

                own_sample = own_track.sample_at(sim_epoch) if own_track is not None else None
                if own_sample is not None:
                    own_lat, own_lon, own_alt = own_sample
                else:
                    own_lat, own_lon, own_alt = center[0], center[1], None

                if abs(own_lat) >= 1e-6 or abs(own_lon) >= 1e-6:
                    chunks.append(
                        encode_frame(
                            encode_report(
                                MSG_OWNSHIP,
                                icao=own_track.icao if own_track is not None else "F00001",
                                lat=own_lat,
                                lon=own_lon,
                                alt_ft=own_alt,
                                callsign=own_track.callsign if own_track is not None else (ownship_callsign or ""),
                            )
                        )
                    )

                for trk in tracks:
                    sample = trk.sample_at(sim_epoch)
                    if sample is None:
                        continue
                    lat, lon, alt = sample
                    chunks.append(
                        encode_frame(
                            encode_report(
                                MSG_TRAFFIC,
                                icao=trk.icao,
                                lat=lat,
                                lon=lon,
                                alt_ft=alt,
                                callsign=trk.callsign,
                            )
                        )
                    )

                # Send each tick's messages in <=1400-byte datagrams (safe UDP MTU).
                batch = bytearray()
                for frame in chunks:
                    if batch and len(batch) + len(frame) > 1400:
                        sock.sendto(bytes(batch), addr)
                        sent_packets += 1
                        batch.clear()
                    batch.extend(frame)
                if batch:
                    sock.sendto(bytes(batch), addr)
                    sent_packets += 1

            if not loop:
                break
    finally:
        sock.close()
    return sent_packets


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="replay_gdl90",
        description="Replay recorded ADS-B JSON traces as paced GDL 90 UDP packets",
    )
    p.add_argument("--adsb", type=Path, required=True, help="path to ADS-B JSON trace file")
    p.add_argument(
        "--start-utc",
        default=None,
        help="ISO-8601 UTC timestamp matching t=0 of playback (defaults to JSON utc_start)",
    )
    p.add_argument(
        "--addr",
        default=f"{DEFAULT_GDL90_HOST}:{DEFAULT_GDL90_PORT}",
        help=f"UDP destination host:port (default {DEFAULT_GDL90_HOST}:{DEFAULT_GDL90_PORT})",
    )
    p.add_argument("--pacing", type=float, default=1.0, help="playback speed multiplier (> 0, default 1.0)")
    p.add_argument("--ownship", default=None, help="optional ownship tail to emit as 0x0A Ownship")
    p.add_argument("--loop", action="store_true", help="repeat continuously until stopped")
    p.add_argument("--duration-sec", type=float, default=None, help="optional max simulated duration (s)")
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if not args.adsb.is_file():
        print(f"replay_gdl90: ADS-B file not found: {args.adsb}", file=sys.stderr)
        return 2
    addr = parse_gdl90_addr(args.addr)
    if addr is None:
        print("replay_gdl90: --addr cannot be 'off'", file=sys.stderr)
        return 2

    stop_event = threading.Event()

    def _on_signal(_signum: int, _frame: Any) -> None:
        stop_event.set()

    signal.signal(signal.SIGINT, _on_signal)
    signal.signal(signal.SIGTERM, _on_signal)

    stream_adsb_trace(
        adsb_path=args.adsb,
        addr=addr,
        pacing=args.pacing,
        start_utc=args.start_utc,
        ownship_callsign=args.ownship,
        loop=args.loop,
        duration_sec=args.duration_sec,
        stop_event=stop_event,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
