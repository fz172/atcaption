"""Shared startup wiring: path resolution + supervised-STT stack construction.

One source of truth for "where are the crispasr binary / model / settings /
socket" and "how do we bring up the supervised server" — used by the daemon
entrypoint (:mod:`atcaption_daemon.__main__`), the test harness
(:mod:`atcaption_daemon.harness`), and (P2.4) ``atcaption doctor``.

Pure stdlib — §12.4.
"""

from __future__ import annotations

import logging
import os
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

__all__ = [
    "DEFAULT_CRISPARS",
    "DEFAULT_CRISPASR",
    "DEFAULT_MODEL",
    "REPO_ROOT",
    "SttStack",
    "build_stt_stack",
    "default_settings_path",
    "default_socket_path",
    "resolve_crispasr",
    "version_string",
]

_LOG = logging.getLogger("atcaption_daemon.launch")

def _find_repo_root(start: Path) -> Path:
    """Locate repo root without assuming a fixed parent depth (safe in wheels)."""
    resolved = start.resolve()
    for parent in resolved.parents:
        if (parent / "config").is_dir() and (parent / "pyproject.toml").is_file():
            return parent
    return Path.cwd()


REPO_ROOT = _find_repo_root(Path(__file__))
DEFAULT_MODEL = REPO_ROOT / "releases" / "model" / "model-q8_0.gguf"
DEFAULT_CRISPASR = REPO_ROOT / "models" / "crispasr" / "crispasr"
DEFAULT_CRISPARS = DEFAULT_CRISPASR  # backwards-compatible alias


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


def resolve_crispasr(explicit: Path | None = None) -> Path:
    """Locate the crispasr binary: explicit → repo default → PATH.

    Raises FileNotFoundError with an actionable message.
    """
    if explicit is not None:
        if not explicit.is_file():
            raise FileNotFoundError(f"crispasr binary not found: {explicit}")
        return explicit
    if DEFAULT_CRISPASR.is_file():
        return DEFAULT_CRISPASR
    on_path = shutil.which("crispasr")
    if on_path:
        return Path(on_path)
    raise FileNotFoundError(
        "crispasr binary not found (looked at models/crispasr/crispasr and PATH); "
        "pass --crispasr-bin"
    )


def version_string(model: Path) -> str:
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


@dataclass(frozen=True, slots=True)
class SttStack:
    """A started, ready-to-transcribe STT stack."""

    supervisor: object  # CrispAsrServerSupervisor (typed loosely to avoid cycles)
    transcriber: object  # ServerTranscriber
    on_server_down: Callable[[], bool]
    version: str


def build_stt_stack(
    *,
    model: Path | None = None,
    crispasr_bin: Path | None = None,
    threads: int | None = None,
    logger: logging.Logger | None = None,
) -> SttStack:
    """Resolve binary+model, start the supervised server, return the live stack.

    Blocks until the server reports ready (seconds; logged with timing). The
    returned :attr:`SttStack.on_server_down` is the recovery hook the runtime
    uses after ``ServerUnavailable``: poke the watchdog and wait for a
    *different* child pid.
    """
    from atcaption_daemon.stt import CrispAsrServerSupervisor, ServerSpec, ServerTranscriber

    log = logger or _LOG
    binary = resolve_crispasr(crispasr_bin)
    model_path = model if model is not None else DEFAULT_MODEL
    if not model_path.is_file():
        raise FileNotFoundError(f"model not found: {model_path}")

    sup = CrispAsrServerSupervisor(ServerSpec(binary=binary, model=model_path, threads=threads))
    log.info("starting crispasr server (%s)…", model_path.name)
    sup.start()

    def on_server_down() -> bool:
        victim = sup.pid
        sup.poke()
        return sup.wait_ready(timeout=180, since_pid=victim)

    return SttStack(
        supervisor=sup,
        transcriber=ServerTranscriber(sup.base_url),
        on_server_down=on_server_down,
        version=version_string(model_path),
    )