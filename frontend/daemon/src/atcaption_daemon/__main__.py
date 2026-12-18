"""``atcaption-daemon`` CLI entrypoint.

Starts the full runtime (tasks P1.9 + P1.10): settings store → hotword stack
→ audio source → energy gate → supervised ``crispasr --server`` → output
pipeline → AF_UNIX JSONL IPC server. The Flutter UI (or any contract client)
connects to the socket and receives transcript/status events; commands
(``set_location``, ``pause``, …) flow back.

Examples::

    # production on the Pi: ALSA capture (device from settings, or explicit)
    atcaption-daemon --source alsa
    atcaption-daemon --source alsa:plughw:2,0 --gps-device /dev/ttyACM0

    # dev on macOS: replay a WAV at 1× with the real model server
    uv run --project frontend/daemon atcaption-daemon \\
        --source file:releases/atc_lora_dataset_v9/test/<clip>.wav --pacing 1.0

``--dry-run`` keeps the P0 planning report; ``--version`` prints the version.
"""

from __future__ import annotations

import argparse
import logging
import os
import signal
import sys
import threading
from dataclasses import dataclass
from pathlib import Path

from atcaption_daemon.launch import (
    DEFAULT_MODEL,
    build_stt_stack,
    default_settings_path,
    default_socket_path,
    resolve_crispasr,
)

_LOG = logging.getLogger("atcaption_daemon.main")


@dataclass(frozen=True, slots=True)
class DaemonConfig:
    """Resolved daemon configuration."""

    source: str  # "alsa[:<device>]" | "file:<path>"
    pacing: float
    socket_path: Path
    model_path: Path
    crispasr_bin: Path | None
    config_path: Path
    log_level: str
    dry_run: bool
    gps_device: str | None = None  # CLI override of settings.gps_device
    logs_dir: Path | None = None  # CLI override of settings.logs_dir (§9)
    stay_alive: bool = False  # keep IPC open after file: source reaches EOF
    loop: bool = False  # repeat file: replay continuously until stopped
    gdl90_addr: str | None = None
    gdl90_traffic_ttl: float = 180.0
    gdl90_radius_nm: float = 20.0
    gdl90_stale_sec: float = 10.0
    config_dir: Path | None = None
    atcaption_src: Path | None = None
    crispasr_threads: int | None = None


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="atcaption-daemon",
        description="ATCaption cockpit daemon: capture, gating, CrispASR server, IPC (REQUIREMENTS §5–§9)",
    )
    p.add_argument(
        "--source",
        default="alsa",
        help=(
            'audio source: "alsa[:<device>]" (production capture via arecord, §5; '
            'device defaults to settings.audio_device) or "file:<path.wav>" (dev replay, §7.3)'
        ),
    )
    p.add_argument(
        "--pacing",
        type=float,
        default=1.0,
        help="file-replay pacing: 1.0 = real time, 0 = as fast as possible (default 1.0)",
    )
    p.add_argument("--socket", type=Path, default=None, help="Unix socket path for UI IPC (§7.1)")
    p.add_argument("--model", type=Path, default=None, help="path to model GGUF (default: config)")
    p.add_argument("--crispasr-bin", type=Path, default=None, help="path to the crispasr binary")
    p.add_argument("--config", type=Path, default=None, help="daemon settings JSON (§7.2, B1)")
    p.add_argument(
        "--gps-device",
        default=None,
        help="GPS serial device for NMEA fixes, e.g. /dev/ttyACM0 (overrides settings.gps_device; §8)",
    )
    p.add_argument(
        "--gdl90-addr",
        default=None,
        help="GDL 90 UDP listen address host:port or 'off' (default from settings: 127.0.0.1:4000)",
    )
    p.add_argument(
        "--gdl90-traffic-ttl",
        type=float,
        default=180.0,
        help="GDL 90 traffic expiry TTL in seconds (default 180.0)",
    )
    p.add_argument(
        "--gdl90-radius-nm",
        type=float,
        default=20.0,
        help="GDL 90 nearby traffic filter radius in nm (default 20.0)",
    )
    p.add_argument(
        "--gdl90-stale-sec",
        type=float,
        default=10.0,
        help="GDL 90 UDP silence timeout in seconds (default 10.0)",
    )
    p.add_argument(
        "--logs-dir",
        type=Path,
        default=None,
        help="diagnostic-log root (§9; overrides settings.logs_dir, default /var/lib/atcaption/logs)",
    )
    p.add_argument(
        "--atcaption-src",
        type=Path,
        default=None,
        help="source dir of the shared atcaption package (fallback loader, B10)",
    )
    p.add_argument(
        "--config-dir",
        type=Path,
        default=None,
        help="directory holding hotword files and airport CSVs (default: repo config/)",
    )
    p.add_argument(
        "--crispasr-threads",
        type=int,
        default=None,
        help="worker threads for crispasr --server (e.g. 3 on Pi 5 alongside gen_gdl90)",
    )
    p.add_argument("--log-level", default="info", choices=("debug", "info", "warning", "error"))
    p.add_argument(
        "--stay-alive",
        action="store_true",
        help="keep the daemon and IPC socket open after a file: source reaches EOF",
    )
    p.add_argument(
        "--loop",
        action="store_true",
        help="loop file: replay continuously until stopped (implies --stay-alive behavior)",
    )
    p.add_argument("--dry-run", action="store_true", help="report the startup plan and exit")
    p.add_argument("--version", action="store_true", help="print version and exit")
    return p


def resolve_config(args: argparse.Namespace) -> DaemonConfig:
    source = args.source
    if source != "alsa" and not source.startswith(("file:", "alsa:")):
        raise SystemExit(f"--source must be 'alsa[:<device>]' or 'file:<path>', got '{source}'")
    if source.startswith("file:") and not Path(source[5:]).is_file():
        raise SystemExit(f"file source not found: {source[5:]}")
    if args.crispasr_bin is not None and not args.crispasr_bin.is_file():
        raise SystemExit(f"--crispasr-bin not found: {args.crispasr_bin}")
    if args.model is not None and not args.model.is_file():
        raise SystemExit(f"--model not found: {args.model}")
    if args.gdl90_addr is not None:
        from atcaption_daemon.gdl90 import parse_gdl90_addr

        try:
            parse_gdl90_addr(args.gdl90_addr)
        except ValueError as exc:
            raise SystemExit(str(exc)) from exc
    if args.config_dir is not None and not args.config_dir.is_dir():
        raise SystemExit(f"--config-dir not found: {args.config_dir}")
    if args.atcaption_src is not None and not args.atcaption_src.is_dir():
        raise SystemExit(f"--atcaption-src not found: {args.atcaption_src}")
    if args.crispasr_threads is not None and (
        isinstance(args.crispasr_threads, bool) or args.crispasr_threads <= 0
    ):
        raise SystemExit(f"--crispasr-threads must be > 0, got {args.crispasr_threads}")
    return DaemonConfig(
        source=source,
        pacing=args.pacing,
        socket_path=args.socket or default_socket_path(),
        model_path=args.model or DEFAULT_MODEL,
        crispasr_bin=args.crispasr_bin,
        config_path=args.config or default_settings_path(),
        log_level=args.log_level,
        dry_run=args.dry_run,
        gps_device=args.gps_device,
        logs_dir=args.logs_dir,
        stay_alive=args.stay_alive,
        loop=args.loop,
        gdl90_addr=args.gdl90_addr,
        gdl90_traffic_ttl=args.gdl90_traffic_ttl,
        gdl90_radius_nm=args.gdl90_radius_nm,
        gdl90_stale_sec=args.gdl90_stale_sec,
        config_dir=args.config_dir,
        atcaption_src=args.atcaption_src,
        crispasr_threads=args.crispasr_threads,
    )


def report_plan(cfg: DaemonConfig) -> None:
    """Print what the daemon would do (``--dry-run``)."""
    import shutil

    print("atcaption-daemon startup plan:")
    pacing = "fast" if not cfg.pacing else f"{cfg.pacing}x"
    if cfg.source.startswith("file:"):
        src_line = f"{cfg.source} (pacing {pacing})"
    elif cfg.source.startswith("alsa:"):
        src_line = f"{cfg.source}"
    else:
        src_line = "alsa (device from settings.audio_device)"
    print(f"  audio source : {src_line}")
    if cfg.source.startswith("alsa") and shutil.which("arecord") is None:
        print("  ⚠ arecord not on PATH — ALSA capture needs the Pi (ALSA userland)")
    print(f"  IPC socket   : {cfg.socket_path}")
    print(f"  model        : {cfg.model_path}{' [present]' if cfg.model_path.is_file() else ' [MISSING]'}")
    try:
        crisp = resolve_crispasr(cfg.crispasr_bin)
    except FileNotFoundError:
        crisp = None
    print(f"  crispasr bin : {crisp or '(not found — pass --crispasr-bin)'}")
    print(f"  settings     : {cfg.config_path}")
    if cfg.gps_device:
        print(f"  gps device   : {cfg.gps_device} (CLI override)")
    if cfg.gdl90_addr:
        print(f"  gdl90 addr   : {cfg.gdl90_addr} (CLI override)")
    if cfg.config_dir:
        print(f"  config dir   : {cfg.config_dir} (CLI override)")
    if cfg.atcaption_src:
        print(f"  atcaption src: {cfg.atcaption_src} (CLI override)")
    if cfg.crispasr_threads is not None:
        print(f"  crispasr thr : {cfg.crispasr_threads} (CLI override)")
    if cfg.logs_dir:
        print(f"  logs dir     : {cfg.logs_dir} (CLI override)")
    print(f"  log level    : {cfg.log_level}")


def run_daemon(cfg: DaemonConfig) -> int:
    """Start the real runtime; block until SIGINT/SIGTERM or source end."""
    # Imported here so --dry-run/--version work without the full stack.
    from atcaption_daemon.audio.file_replay import FileReplaySource
    from atcaption_daemon.hotwords.stack import HotwordStackManager
    from atcaption_daemon.ipc.server import IpcServer
    from atcaption_daemon.runtime import DaemonRuntime
    from atcaption_daemon.settings import SettingsStore

    # -- settings + hotwords ------------------------------------------------------
    if cfg.atcaption_src is not None:
        os.environ["ATCAPTION_SRC"] = str(cfg.atcaption_src)
    store = SettingsStore(cfg.config_path)
    settings = store.load()
    if store.corrupt:
        _LOG.warning("settings corrupt, using defaults: %s", store.last_load_error)
    stacks = HotwordStackManager(
        config_dir=cfg.config_dir,
        src_dir=str(cfg.atcaption_src) if cfg.atcaption_src is not None else None,
    )

    # -- audio source (§5/§7.3: the ONE platform seam) --------------------------------
    if cfg.source.startswith("alsa"):
        from atcaption_daemon.audio.alsa import DEFAULT_DEVICE, AlsaLiveSource

        # explicit "alsa:<device>" wins over settings.audio_device (§5).
        explicit = cfg.source.split(":", 1)[1] if ":" in cfg.source else None
        device = explicit or settings.audio_device or DEFAULT_DEVICE
        source = AlsaLiveSource(device)
    else:
        source = FileReplaySource([Path(cfg.source[5:])], pacing=cfg.pacing or None, loop=cfg.loop)

    # -- STT: supervised server + backend (shared wiring, launch.py) ------------------
    stack = build_stt_stack(
        model=cfg.model_path,
        crispasr_bin=cfg.crispasr_bin,
        threads=cfg.crispasr_threads,
        logger=_LOG,
    )

    # -- runtime + IPC ---------------------------------------------------------------------
    runtime = DaemonRuntime(
        source=source,
        transcriber=stack.transcriber,
        settings_store=store,
        stack_manager=stacks,
        version=stack.version,
        on_server_down=stack.on_server_down,
        logs_dir=cfg.logs_dir,
        gps_device=cfg.gps_device,
        gdl90_addr=cfg.gdl90_addr,
        gdl90_traffic_ttl=cfg.gdl90_traffic_ttl,
        gdl90_radius_nm=cfg.gdl90_radius_nm,
        gdl90_stale_sec=cfg.gdl90_stale_sec,
    )
    ipc = IpcServer(
        cfg.socket_path,
        state_provider=runtime.build_state,
        on_command=lambda client, cmd: _dispatch(ipc, runtime, client, cmd),
    )
    runtime.attach_ipc(ipc)

    stop_event = threading.Event()

    def _on_signal(signum, _frame):  # noqa: ANN001 — signal handler signature
        _LOG.info("signal %d received; shutting down", signum)
        stop_event.set()

    signal.signal(signal.SIGINT, _on_signal)
    signal.signal(signal.SIGTERM, _on_signal)

    rc = 0
    try:
        runtime.start()
        ipc.start()
        print(
            f"atcaption-daemon ready — socket {cfg.socket_path} "
            f"({runtime.rx}; source: {source.describe()})",
            flush=True,
        )
        runtime.wait(stop_event, exit_on_source_end=not (cfg.stay_alive or cfg.loop))
    except KeyboardInterrupt:
        pass
    except Exception as exc:  # noqa: BLE001 — report, don't traceback-spam on the Pi
        _LOG.exception("daemon failed")
        rc = 1
        print(f"ERROR: {exc}", file=sys.stderr)
    finally:
        runtime.stop()
        ipc.stop()
        stack.supervisor.stop()
        print("atcaption-daemon stopped.", flush=True)
    return rc


def _dispatch(ipc, runtime, client, cmd) -> None:  # noqa: ANN001 — wiring glue
    """Run one command and route its reply (ack/state) back to the client."""
    reply = runtime.handle_command(client, cmd)
    if reply is not None:
        ipc.send(client, reply)


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv and argv[0] == "doctor":
        # §11.4 environment self-check (same module the atcaption-doctor script runs).
        from atcaption_daemon.doctor import doctor_main

        return doctor_main(argv[1:])
    args = build_parser().parse_args(argv)
    if args.version:
        from atcaption_daemon import __version__

        print(f"atcaption-daemon {__version__}")
        return 0
    logging.basicConfig(
        level=getattr(logging, args.log_level.upper(), logging.INFO),
        format="%(levelname)s %(name)s: %(message)s",
    )
    if args.atcaption_src:
        os.environ["ATCAPTION_SRC"] = str(args.atcaption_src)
    cfg = resolve_config(args)
    report_plan(cfg)
    if cfg.dry_run:
        return 0
    return run_daemon(cfg)


if __name__ == "__main__":
    sys.exit(main())