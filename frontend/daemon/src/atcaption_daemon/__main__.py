"""``atcaption-daemon`` CLI entrypoint.

Starts the full runtime (tasks P1.9 + P1.10): settings store → hotword stack
→ audio source → energy gate → supervised ``crispasr --server`` → output
pipeline → AF_UNIX JSONL IPC server. The Flutter UI (or any contract client)
connects to the socket and receives transcript/status events; commands
(``set_location``, ``pause``, …) flow back.

Examples::

    # dev on macOS: replay a WAV at 1× with the real model server
    uv run --project frontend/daemon python -m atcaption_daemon \\
        --source file:releases/atc_lora_dataset_v7/test/<clip>.wav --pacing 1.0

    # production on the Pi (P1.12 lands the ALSA source)
    atcaption-daemon --source alsa

``--dry-run`` keeps the P0 planning report; ``--version`` prints the version.
"""

from __future__ import annotations

import argparse
import logging
import os
import shutil
import signal
import subprocess
import sys
import threading
from dataclasses import dataclass
from pathlib import Path

_LOG = logging.getLogger("atcaption_daemon.main")

REPO_ROOT = Path(__file__).resolve().parents[4]
DEFAULT_MODEL = REPO_ROOT / "releases" / "model" / "model-q8_0.gguf"
DEFAULT_CRISPARS = REPO_ROOT / "models" / "crispasr" / "crispasr"


@dataclass(frozen=True, slots=True)
class DaemonConfig:
    """Resolved daemon configuration."""

    source: str  # "alsa" | "file:<path>"
    pacing: float
    socket_path: Path
    model_path: Path
    crispasr_bin: Path | None
    config_path: Path
    log_level: str
    dry_run: bool


def default_socket_path() -> Path:
    """XDG runtime dir on the Pi; a per-user tmp dir elsewhere (dev macOS)."""
    xdg = os.environ.get("XDG_RUNTIME_DIR")
    if xdg:
        return Path(xdg) / "atcaption" / "daemon.sock"
    return Path("/tmp") / f"atcaption-{os.environ.get('USER', 'dev')}" / "daemon.sock"


def default_settings_path() -> Path:
    """XDG config dir convention (``~/.config/atcaption/settings.json``)."""
    xdg = os.environ.get("XDG_CONFIG_HOME")
    base = Path(xdg) if xdg else Path.home() / ".config"
    return base / "atcaption" / "settings.json"


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="atcaption-daemon",
        description="ATCaption cockpit daemon: capture, gating, CrispASR server, IPC (REQUIREMENTS §5–§9)",
    )
    p.add_argument(
        "--source",
        default="alsa",
        help='audio source: "alsa" (production, P1.12) or "file:<path.wav>" (dev replay, §7.3)',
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
    if args.crispasr_bin is not None and not args.crispasr_bin.is_file():
        raise SystemExit(f"--crispasr-bin not found: {args.crispasr_bin}")
    if args.model is not None and not args.model.is_file():
        raise SystemExit(f"--model not found: {args.model}")
    return DaemonConfig(
        source=source,
        pacing=args.pacing,
        socket_path=args.socket or default_socket_path(),
        model_path=args.model or DEFAULT_MODEL,
        crispasr_bin=args.crispasr_bin,
        config_path=args.config or default_settings_path(),
        log_level=args.log_level,
        dry_run=args.dry_run,
    )


def report_plan(cfg: DaemonConfig) -> None:
    """Print what the daemon would do (``--dry-run``)."""
    print("atcaption-daemon startup plan:")
    pacing = "fast" if not cfg.pacing else f"{cfg.pacing}x"
    print(f"  audio source : {cfg.source}" + (f" (pacing {pacing})" if cfg.source.startswith("file:") else ""))
    print(f"  IPC socket   : {cfg.socket_path}")
    print(f"  model        : {cfg.model_path}{' [present]' if cfg.model_path.is_file() else ' [MISSING]'}")
    crisp = cfg.crispasr_bin or (DEFAULT_CRISPARS if DEFAULT_CRISPARS.is_file() else shutil.which("crispasr"))
    print(f"  crispasr bin : {crisp or '(not found — pass --crispasr-bin)'}")
    print(f"  settings     : {cfg.config_path}")
    print(f"  log level    : {cfg.log_level}")


def _resolve_crispasr(cfg: DaemonConfig) -> Path:
    if cfg.crispasr_bin is not None:
        return cfg.crispasr_bin
    if DEFAULT_CRISPARS.is_file():
        return DEFAULT_CRISPARS
    on_path = shutil.which("crispasr")
    if on_path:
        return Path(on_path)
    raise SystemExit(
        "crispasr binary not found (looked at models/crispasr/crispasr and PATH); "
        "pass --crispasr-bin"
    )


def _version_string(model: Path) -> str:
    """``<git-short-sha>+<model-file>`` — the ``state.version`` identity (§12.3)."""
    try:
        sha = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            timeout=5,
            check=True,
        ).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        sha = ""
    return f"{sha}+{model.name}" if sha else model.stem


def run_daemon(cfg: DaemonConfig) -> int:
    """Start the real runtime; block until SIGINT/SIGTERM or source end."""
    # Imported here so --dry-run/--version work without the full stack.
    from atcaption_daemon.audio.file_replay import FileReplaySource
    from atcaption_daemon.hotwords.stack import HotwordStackManager
    from atcaption_daemon.ipc.server import IpcServer
    from atcaption_daemon.runtime import DaemonRuntime
    from atcaption_daemon.settings import SettingsStore
    from atcaption_daemon.stt import CrispAsrServerSupervisor, ServerSpec, ServerTranscriber

    if cfg.source == "alsa":
        raise SystemExit("ALSA source lands with P1.12; use --source file:<path.wav> for now")
    if not cfg.model_path.is_file():
        raise SystemExit(f"model not found: {cfg.model_path}")
    crispasr = _resolve_crispasr(cfg)

    # -- settings + hotwords ------------------------------------------------------
    store = SettingsStore(cfg.config_path)
    settings = store.load()
    if store.corrupt:
        _LOG.warning("settings corrupt, using defaults: %s", store.last_load_error)
    stacks = HotwordStackManager()

    # -- audio source ----------------------------------------------------------------
    source = FileReplaySource([Path(cfg.source[5:])], pacing=cfg.pacing or None)

    # -- STT: supervisor + server backend ----------------------------------------------
    spec = ServerSpec(binary=crispasr, model=cfg.model_path)
    supervisor = CrispAsrServerSupervisor(spec)
    _LOG.info("starting crispasr server (%s)…", cfg.model_path.name)
    supervisor.start()  # blocking until /health ok — seconds, logged with timing

    def on_server_down() -> bool:
        """Recovery hook: poke the watchdog, wait for a *different* child."""
        victim = supervisor.pid
        supervisor.poke()
        return supervisor.wait_ready(timeout=180, since_pid=victim)

    transcriber = ServerTranscriber(supervisor.base_url)

    # -- runtime + IPC ---------------------------------------------------------------------
    runtime = DaemonRuntime(
        source=source,
        transcriber=transcriber,
        settings_store=store,
        stack_manager=stacks,
        version=_version_string(cfg.model_path),
        on_server_down=on_server_down,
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
        runtime.wait(stop_event, exit_on_source_end=True)
    except KeyboardInterrupt:
        pass
    except Exception as exc:  # noqa: BLE001 — report, don't traceback-spam on the Pi
        _LOG.exception("daemon failed")
        rc = 1
        print(f"ERROR: {exc}", file=sys.stderr)
    finally:
        runtime.stop()
        ipc.stop()
        supervisor.stop()
        print("atcaption-daemon stopped.", flush=True)
    return rc


def _dispatch(ipc, runtime, client, cmd) -> None:  # noqa: ANN001 — wiring glue
    """Run one command and route its reply (ack/state) back to the client."""
    reply = runtime.handle_command(client, cmd)
    if reply is not None:
        ipc.send(client, reply)


def main(argv: list[str] | None = None) -> int:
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