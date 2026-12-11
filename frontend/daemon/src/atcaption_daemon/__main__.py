"""``atcaption-daemon`` CLI entrypoint.

P0 skeleton: argument parsing, path resolution, and a startup plan report.
The pipeline itself (capture → gate → inference → IPC) lands with the P1
tasks; until then the daemon starts in a dry-run mode that reports what it
*would* do — enough for ``doctor`` (§11.4) and scaffolding verification.
"""

from __future__ import annotations

import argparse
import os
import sys
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True, slots=True)
class DaemonConfig:
    """Resolved daemon configuration (P1 fleshes this out)."""

    source: str  # "alsa" | "file:<path>"
    socket_path: Path
    model_path: Path
    crispasr_bin: Path | None
    config_path: Path | None
    log_level: str
    dry_run: bool


def default_socket_path() -> Path:
    """XDG runtime dir on the Pi; a per-user tmp dir elsewhere (dev macOS)."""
    xdg = os.environ.get("XDG_RUNTIME_DIR")
    if xdg:
        return Path(xdg) / "atcaption" / "daemon.sock"
    return Path("/tmp") / f"atcaption-{os.environ.get('USER', 'dev')}" / "daemon.sock"


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="atcaption-daemon",
        description="ATCaption cockpit daemon: capture, gating, CrispASR server, IPC (REQUIREMENTS §5–§9)",
    )
    p.add_argument(
        "--source",
        default="alsa",
        help='audio source: "alsa" (production) or "file:<path.wav>" (dev replay, §7.3)',
    )
    p.add_argument("--socket", type=Path, default=None, help="Unix socket path for UI IPC (§7.1)")
    p.add_argument("--model", type=Path, default=None, help="path to model GGUF (default: config)")
    p.add_argument("--crispasr-bin", type=Path, default=None, help="path to the crispasr binary")
    p.add_argument("--config", type=Path, default=None, help="daemon settings JSON (§7.2)")
    p.add_argument(
        "--atcaption-src",
        type=Path,
        default=None,
        help="source dir of the shared atcaption package (fallback loader, B10)",
    )
    p.add_argument("--log-level", default="info", choices=("debug", "info", "warning", "error"))
    p.add_argument("--dry-run", action="store_true", help="report the startup plan and exit")
    p.add_argument("--version", action="store_true", help="print version and exit")
    return p


def resolve_config(args: argparse.Namespace) -> DaemonConfig:
    source = args.source
    if source != "alsa" and not source.startswith("file:"):
        raise SystemExit(f"--source must be 'alsa' or 'file:<path>', got '{source}'")
    if source.startswith("file:") and not Path(source[5:]).is_file():
        raise SystemExit(f"file source not found: {source[5:]}")
    return DaemonConfig(
        source=source,
        socket_path=args.socket or default_socket_path(),
        model_path=args.model or Path("releases/model/model-q8_0.gguf"),
        crispasr_bin=args.crispasr_bin,
        config_path=args.config,
        log_level=args.log_level,
        dry_run=args.dry_run,
    )


def report_plan(cfg: DaemonConfig) -> None:
    """Print what the daemon would do — the P0 dry-run surface."""
    print("atcaption-daemon startup plan (dry run — pipeline lands with P1):")
    print(f"  audio source : {cfg.source}")
    print(f"  IPC socket   : {cfg.socket_path}")
    print(f"  model        : {cfg.model_path}{' [present]' if cfg.model_path.is_file() else ' [MISSING]'}")
    print(f"  crispasr bin : {cfg.crispasr_bin or '(from config/PATH)'}")
    print(f"  settings     : {cfg.config_path or '(defaults)'}")
    print(f"  log level    : {cfg.log_level}")


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.version:
        from atcaption_daemon import __version__

        print(f"atcaption-daemon {__version__}")
        return 0
    cfg = resolve_config(args)
    report_plan(cfg)
    if not cfg.dry_run:
        # P0 skeleton: the runtime is wired up by tasks P1.1–P1.13.
        print("\nDaemon runtime not wired yet (tasks P1.1–P1.13). Use --dry-run, or wait for P1.")
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
