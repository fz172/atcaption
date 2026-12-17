"""``atcaption doctor`` — the environment self-check (§11.4, task P2.4).

Verifies, on either platform, that a daemon install can actually run:

1. **python** — interpreter inside the daemon's supported range (>=3.11,<3.13),
2. **model** — GGUF present, magic bytes ok, sha256 verified against the
   VERSION manifest when one is available (``--quick`` skips hashing),
3. **crispasr** — binary resolves, executable, platform-correct magic
   (Mach-O/fat on macOS, ELF on Linux), and actually runs (``--version``
   probe; skipped by ``--quick``),
4. **hotwords** — ``atc_hotwords.txt`` + ``aircraft_airlines_hotwords.txt``
   present and non-empty (the daemon degrades gracefully without them, but a
   silent quality drop is exactly what doctor exists to catch),
5. **airports** — ``airport_coords.csv`` present and loadable through the
   shared index loader,
6. **settings** — settings JSON loads (missing → first-boot defaults, warn;
   corrupt → warn with the store's error; unwritable parent → fail),
7. **socket** — IPC socket path within the AF_UNIX length limit, parent
   directory writable/creatable, existing socket probed (running/stale → warn),
8. **alsa** — (production only) ``arecord -l`` enumerates capture devices and
   the configured ``audio_device`` appears (non-Linux hosts: skip),
9. **version** — VERSION manifest (``deploy/version.py`` output) found and
   reported; without one, the git-sha identity is reported as a warn.

Runs as the final step of the harness and the Pi install script (§11.4/§12.2);
shipped as the ``atcaption-doctor`` console script (the root ``atcaption``
distribution is never installed on the Pi — B10/Q13 — so the doctor lives in
the daemon package) plus ``atcaption-daemon doctor`` /
``atcaption-harness doctor`` dispatches.

Exit code: **0** when no check fails (warnings are informational), **1** when
any check fails. Pure stdlib — §12.4.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import os
import platform
import re
import shutil
import socket
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from atcaption_daemon.launch import (
    DEFAULT_MODEL,
    REPO_ROOT,
    default_settings_path,
    default_socket_path,
    resolve_crispasr,
    version_string,
)

__all__ = [
    "CheckResult",
    "DoctorConfig",
    "DoctorReport",
    "check_gdl90",
    "doctor_main",
    "format_doctor_report",
    "parse_arecord_list",
    "run_doctor",
]

_LOG = logging.getLogger("atcaption_daemon.doctor")

#: AF_UNIX ``sun_path`` capacity is 104 (macOS/BSD) / 108 (Linux); stay under
#: both with margin — a path this long is a config bug, not a runtime detail.
_SOCKET_PATH_LIMIT = 100

#: Daemon interpreter support range (frontend/daemon/pyproject.toml requires-python).
_PY_MIN = (3, 11)
_PY_MAX_EXCLUSIVE = (3, 13)

_MACHO_MAGICS = {
    b"\xcf\xfa\xed\xfe",  # MH_MAGIC_64 little-endian
    b"\xce\xfa\xed\xfe",  # MH_MAGIC 32-bit little-endian
    b"\xfe\xed\xfa\xcf",  # MH_MAGIC_64 big-endian
    b"\xfe\xed\xfa\xce",  # MH_MAGIC big-endian
    b"\xca\xfe\xba\xbe",  # fat binary
    b"\xbe\xba\xfe\xca",  # fat binary (reversed)
    b"\xca\xfe\xba\xbf",  # fat binary with 64-bit slices
    b"\xbf\xba\xfe\xca",  # fat binary (reversed, 64-bit)
}
_ELF_MAGIC = b"\x7fELF"


# ---------------------------------------------------------------------------
# results
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class CheckResult:
    """One check's verdict. ``status`` ∈ ok / warn / fail / skip."""

    name: str
    status: str
    detail: str
    fix: str | None = None

    @property
    def failed(self) -> bool:
        return self.status == "fail"


@dataclass(slots=True)
class DoctorReport:
    """All check results + the identity lines the report header carries."""

    results: list[CheckResult] = field(default_factory=list)
    host: str = ""
    version_line: str = ""

    @property
    def exit_code(self) -> int:
        return 1 if any(r.failed for r in self.results) else 0

    def counts(self) -> dict[str, int]:
        out = {"ok": 0, "warn": 0, "fail": 0, "skip": 0}
        for r in self.results:
            out[r.status] = out.get(r.status, 0) + 1
        return out

    def to_json(self) -> dict[str, Any]:
        return {
            "host": self.host,
            "version": self.version_line,
            "exit_code": self.exit_code,
            "counts": self.counts(),
            "checks": [
                {"name": r.name, "status": r.status, "detail": r.detail, "fix": r.fix}
                for r in self.results
            ],
        }


# ---------------------------------------------------------------------------
# config
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class DoctorConfig:
    """What to check. ``None`` → the daemon's normal default resolution.

    Every field is injectable so tests can build a fully synthetic (broken or
    healthy) environment without touching the real one.
    """

    model: Path | None = None
    crispasr_bin: Path | None = None
    settings_path: Path | None = None
    socket_path: Path | None = None
    #: Directory holding atc_hotwords.txt / aircraft_airlines_hotwords.txt /
    #: airport_coords.csv (default: the repo's ``config/``).
    config_dir: Path | None = None
    #: Source dir of the shared atcaption package (B10 / --atcaption-src).
    atcaption_src: Path | None = None
    #: Optional GDL 90 UDP address override ("host:port" or "off").
    gdl90_addr: str | None = None
    #: Seconds to wait for a live GDL 90 UDP packet during probe.
    gdl90_probe_sec: float = 0.5
    #: Explicit VERSION manifest (default: discovery — see :func:`_find_version_manifest`).
    version_path: Path | None = None
    #: Skip the slow parts (model sha256, crispasr ``--version`` probe).
    quick: bool = False


# ---------------------------------------------------------------------------
# VERSION manifest discovery
# ---------------------------------------------------------------------------


def _find_version_manifest(cfg: DoctorConfig) -> Path | None:
    """VERSION manifest: explicit (exclusive when set) → ``$ATCAPTION_VERSION`` → repo/cwd/dist."""
    if cfg.version_path is not None:
        p = Path(cfg.version_path)
        return p if p.is_file() else None
    candidates: list[Path] = []
    env = os.environ.get("ATCAPTION_VERSION")
    if env:
        candidates.append(Path(env))
    candidates += [
        REPO_ROOT / "VERSION",
        REPO_ROOT / "dist" / "VERSION",
        Path.cwd() / "VERSION",
    ]
    for p in candidates:
        if p.is_file():
            return p
    return None


def _as_dict(val: Any) -> dict[str, Any]:
    return val if isinstance(val, dict) else {}


def _load_version_manifest(path: Path | None) -> dict[str, Any]:
    if path is None:
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        _LOG.warning("VERSION manifest unreadable (%s): %s", path, exc)
        return {}
    return data if isinstance(data, dict) else {}


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


# ---------------------------------------------------------------------------
# checks
# ---------------------------------------------------------------------------


def check_python() -> CheckResult:
    vi = sys.version_info
    # Index access (not attributes) so tests can monkeypatch a plain tuple.
    got = (vi[0], vi[1])
    name = f"CPython {vi[0]}.{vi[1]}.{vi[2]}"
    if not (_PY_MIN <= got < _PY_MAX_EXCLUSIVE):
        return CheckResult(
            "python",
            "fail",
            f"{name} is outside the daemon's supported range "
            f">={_PY_MIN[0]}.{_PY_MIN[1]},<{_PY_MAX_EXCLUSIVE[0]}.{_PY_MAX_EXCLUSIVE[1]}",
            fix="run inside the project venv (uv sync --all-packages provisions it)",
        )
    return CheckResult("python", "ok", f"{name} (supported range {_PY_MIN[0]}.{_PY_MIN[1]}–{_PY_MAX_EXCLUSIVE[0]}.{_PY_MAX_EXCLUSIVE[1] - 1})")


def check_model(cfg: DoctorConfig, manifest: dict[str, Any]) -> CheckResult:
    path = Path(cfg.model) if cfg.model else DEFAULT_MODEL
    if not path.is_file():
        return CheckResult(
            "model",
            "fail",
            f"model not found: {path}",
            fix="stage releases/model/model-q8_0.gguf (or pass --model)",
        )
    try:
        with path.open("rb") as fh:
            magic = fh.read(4)
    except OSError as exc:
        return CheckResult("model", "fail", f"model unreadable ({path}): {exc}")
    if magic != b"GGUF":
        return CheckResult(
            "model",
            "fail",
            f"model is not a GGUF file (magic {magic!r}): {path}",
            fix="re-copy the model artifact (truncated/wrong file?)",
        )
    size_mb = path.stat().st_size / (1024 * 1024)
    if cfg.quick:
        return CheckResult("model", "ok", f"{path.name} — {size_mb:.1f} MiB, GGUF magic ok (checksum skipped: --quick)")
    expected = _as_dict(manifest.get("model")).get("sha256")
    if not expected:
        return CheckResult(
            "model",
            "ok",
            f"{path.name} — {size_mb:.1f} MiB, GGUF magic ok (no VERSION manifest — checksum skipped)",
        )
    digest = _sha256(path)
    if digest == expected:
        return CheckResult("model", "ok", f"{path.name} — {size_mb:.1f} MiB, sha256 {digest[:16]}… matches VERSION manifest")
    return CheckResult(
        "model",
        "fail",
        f"model sha256 {digest[:16]}… != VERSION manifest {str(expected)[:16]}… ({path})",
        fix="artifact corrupted or mixed versions — re-stage the model",
    )


def _binary_format(path: Path) -> str:
    """Classify a binary by magic bytes: ``elf`` / ``macho`` / ``fat`` / ``script`` / ``other``."""
    try:
        with path.open("rb") as fh:
            head = fh.read(4)
    except OSError:
        return "other"
    if head.startswith(b"#!"):
        return "script"
    if head == _ELF_MAGIC:
        return "elf"
    if head in _MACHO_MAGICS:
        return "fat" if head[:2] in (b"\xca\xfe", b"\xbe\xba") else "macho"
    return "other"


def check_crispasr(cfg: DoctorConfig, manifest: dict[str, Any]) -> CheckResult:
    try:
        path = resolve_crispasr(cfg.crispasr_bin)
    except FileNotFoundError as exc:
        return CheckResult("crispasr", "fail", str(exc), fix="install the crispasr binary or pass --crispasr-bin")
    if not os.access(path, os.X_OK):
        return CheckResult(
            "crispasr",
            "fail",
            f"crispasr binary is not executable: {path}",
            fix=f"chmod +x {path}",
        )
    fmt = _binary_format(path)
    sysname = platform.system()
    if fmt == "other":
        if cfg.quick:
            return CheckResult(
                "crispasr",
                "fail",
                f"crispasr has unrecognized binary format ({path})",
                fix="re-stage the binary for this host",
            )
        detail_fmt = "unrecognized binary format"
    elif sysname == "Darwin" and fmt == "elf":
        return CheckResult(
            "crispasr",
            "fail",
            f"crispasr is an ELF binary on macOS ({path})",
            fix="use the darwin binary (or run on the Pi)",
        )
    elif sysname == "Linux" and fmt in ("macho", "fat"):
        return CheckResult(
            "crispasr",
            "fail",
            f"crispasr is a Mach-O binary on Linux ({path})",
            fix="use the linux-arm64 binary",
        )
    else:
        detail_fmt = {"elf": "ELF", "macho": "Mach-O", "fat": "fat binary", "script": "script"}[fmt]
    # Checksum vs the VERSION manifest (only hash when manifest provides expected).
    sha_note = ""
    if not cfg.quick:
        expected = _as_dict(manifest.get("crispasr")).get("sha256")
        if expected:
            digest = _sha256(path)
            if digest != expected:
                return CheckResult(
                    "crispasr",
                    "fail",
                    f"crispasr sha256 {digest[:16]}… != VERSION manifest {str(expected)[:16]}… ({path})",
                    fix="artifact corrupted or mixed versions — re-stage the binary",
                )
            sha_note = f", sha256 {digest[:16]}…"
    version_note = ""
    if not cfg.quick:
        try:
            proc = subprocess.run(
                [str(path), "--version"], capture_output=True, text=True, timeout=15
            )
        except (OSError, subprocess.SubprocessError) as exc:
            return CheckResult(
                "crispasr",
                "fail",
                f"crispasr exists but will not run ({path}): {exc}",
                fix="wrong architecture for this host? re-stage the binary",
            )
        if proc.returncode != 0:
            tail = (proc.stderr or proc.stdout or "").strip().splitlines()
            return CheckResult(
                "crispasr",
                "fail",
                f"crispasr --version exited {proc.returncode}: {tail[-1] if tail else '(no output)'}",
            )
        m = re.search(r"version\s*:\s*(\S+)", proc.stdout)
        version_note = f", v{m.group(1)}" if m else ""
    return CheckResult("crispasr", "ok", f"{path} — {detail_fmt}, executable{version_note}{sha_note}")


def check_hotwords(cfg: DoctorConfig) -> CheckResult:
    from atcaption_daemon.hotwords.stack import _parse_hotword_file

    base = Path(cfg.config_dir) if cfg.config_dir else REPO_ROOT / "config"
    problems: list[str] = []
    parts: list[str] = []
    for name in ("atc_hotwords.txt", "aircraft_airlines_hotwords.txt"):
        path = base / name
        if not path.is_file():
            problems.append(f"{name} missing")
            continue
        phrases = _parse_hotword_file(path)
        if not phrases:
            problems.append(f"{name} is empty/unparseable")
            continue
        parts.append(f"{name} ({len(phrases)} phrases)")
    if problems:
        return CheckResult(
            "hotwords",
            "fail",
            "; ".join(problems),
            fix=f"stage the config/ hotword files (daemon degrades to no biasing without them)",
        )
    return CheckResult("hotwords", "ok", ", ".join(parts))


def check_airports(cfg: DoctorConfig) -> CheckResult:
    from atcaption_daemon import shared

    base = Path(cfg.config_dir) if cfg.config_dir else REPO_ROOT / "config"
    src_dir = str(cfg.atcaption_src) if cfg.atcaption_src else None
    try:
        mod = shared.airports_module(src_dir)
    except Exception as exc:  # noqa: BLE001 — doctor reports, never crashes
        return CheckResult(
            "airports",
            "fail",
            f"shared airports module failed to load: {exc}",
            fix="pass --atcaption-src or install shared atcaption modules",
        )

    coords_path = base / "airport_coords.csv"
    if not coords_path.is_file():
        return CheckResult(
            "airports",
            "fail",
            f"airport index not found: {coords_path}",
            fix="stage config/airport_coords.csv (the GPS-driven overlay needs it)",
        )
    try:
        records = mod.load_airport_index(coords_path)
    except Exception as exc:  # noqa: BLE001 — doctor reports, never crashes
        return CheckResult(
            "airports",
            "fail",
            f"airport index unreadable ({coords_path}): {exc}",
            fix="check the CSV header/lat/lon columns — rebuild via frontend/tools/build_airport_index.py",
        )
    if not records:
        return CheckResult(
            "airports",
            "fail",
            f"airport index has 0 records: {coords_path}",
            fix="rebuild via frontend/tools/build_airport_index.py",
        )

    runways_path = base / "airport_runways.csv"
    if not runways_path.is_file():
        return CheckResult(
            "airports",
            "fail",
            f"airport runways index not found: {runways_path}",
            fix="generate via frontend/tools/build_airport_index.py",
        )
    try:
        runways = mod.load_runways_index(runways_path) if hasattr(mod, "load_runways_index") else {}
    except Exception as exc:  # noqa: BLE001
        return CheckResult(
            "airports",
            "fail",
            f"airport runways index unreadable ({runways_path}): {exc}",
            fix="rebuild via frontend/tools/build_airport_index.py",
        )
    if not runways:
        return CheckResult(
            "airports",
            "fail",
            f"airport runways index has 0 records: {runways_path}",
            fix="rebuild via frontend/tools/build_airport_index.py",
        )

    freqs_path = base / "airport_frequencies.csv"
    if not freqs_path.is_file():
        return CheckResult(
            "airports",
            "fail",
            f"airport frequencies index not found: {freqs_path}",
            fix="generate via frontend/tools/build_airport_index.py --with-frequencies",
        )
    try:
        freqs = (
            mod.load_frequencies_index(freqs_path)
            if hasattr(mod, "load_frequencies_index")
            else {}
        )
    except Exception as exc:  # noqa: BLE001
        return CheckResult(
            "airports",
            "fail",
            f"airport frequencies index unreadable ({freqs_path}): {exc}",
            fix="rebuild via frontend/tools/build_airport_index.py --with-frequencies",
        )
    if not freqs:
        return CheckResult(
            "airports",
            "fail",
            f"airport frequencies index has 0 records: {freqs_path}",
            fix="rebuild via frontend/tools/build_airport_index.py --with-frequencies",
        )

    detail = (
        f"airport_coords.csv ({len(records):,}), airport_runways.csv ({len(runways):,}), "
        f"airport_frequencies.csv ({len(freqs):,})"
    )
    taxiways_path = base / "airport_taxiways.csv"
    if taxiways_path.is_file():
        try:
            taxiways = (
                mod.load_taxiways_index(taxiways_path)
                if hasattr(mod, "load_taxiways_index")
                else {}
            )
        except Exception as exc:  # noqa: BLE001
            return CheckResult(
                "airports",
                "fail",
                f"airport taxiways index unreadable ({taxiways_path}): {exc}",
                fix="rebuild via frontend/tools/build_airport_index.py --with-taxiways",
            )
        if not taxiways:
            return CheckResult(
                "airports",
                "fail",
                f"airport taxiways index has 0 records: {taxiways_path}",
                fix="rebuild via frontend/tools/build_airport_index.py --with-taxiways",
            )
        detail = f"{detail}, airport_taxiways.csv ({len(taxiways):,})"

    return CheckResult("airports", "ok", f"{detail} — all load clean")


def _check_settings_and_load(cfg: DoctorConfig) -> tuple[CheckResult, Any | None]:
    from atcaption_daemon.settings import SettingsStore

    path = Path(cfg.settings_path) if cfg.settings_path else default_settings_path()
    if path.is_dir():
        return (
            CheckResult(
                "settings",
                "fail",
                f"settings path is a directory: {path}",
                fix="remove the directory or pass a settings file via --config",
            ),
            None,
        )
    parent_ok = _parent_writable(path.parent)
    if not path.is_file():
        if not parent_ok:
            return (
                CheckResult(
                    "settings",
                    "fail",
                    f"settings not found: {path} — and the parent directory is not writable",
                    fix="create the settings directory (the daemon persists here)",
                ),
                None,
            )
        return (
            CheckResult(
                "settings",
                "warn",
                f"settings not found: {path} — first boot creates defaults",
            ),
            None,
        )
    if not parent_ok:
        return (
            CheckResult(
                "settings",
                "fail",
                f"settings directory is not writable: {path.parent}",
                fix="the daemon cannot persist settings here",
            ),
            None,
        )
    store = SettingsStore(path)
    settings = store.load()
    if store.corrupt:
        return (
            CheckResult(
                "settings",
                "warn",
                f"settings corrupt — defaults in effect: {store.last_load_error}",
                fix=f"inspect/repair {path} (the daemon keeps running on defaults)",
            ),
            settings,
        )
    ident = settings.location_ident or "none"
    return (
        CheckResult(
            "settings",
            "ok",
            f"{path} — location {ident}, radius {settings.radius_nm:g} nm, squelch {settings.squelch:g}",
        ),
        settings,
    )


def check_settings(cfg: DoctorConfig) -> CheckResult:
    return _check_settings_and_load(cfg)[0]


def _parent_writable(parent: Path) -> bool:
    """True when ``parent`` is a writable directory, or its nearest existing ancestor is."""
    p = parent
    while not p.exists():
        parent_of_p = p.parent
        if parent_of_p == p:
            return False
        p = parent_of_p
    return p.is_dir() and os.access(p, os.W_OK | os.X_OK)


def check_socket(cfg: DoctorConfig) -> CheckResult:
    path = Path(cfg.socket_path) if cfg.socket_path else default_socket_path()
    s = str(path)
    if "\x00" in s:
        return CheckResult(
            "socket",
            "fail",
            "socket path contains a NUL byte — bind() can never succeed",
            fix="choose a plain path without control characters",
        )
    s_bytes = len(os.fsencode(s))
    if s_bytes > _SOCKET_PATH_LIMIT:
        return CheckResult(
            "socket",
            "fail",
            f"socket path is {s_bytes} bytes (> {_SOCKET_PATH_LIMIT}); AF_UNIX sun_path caps at ~104",
            fix="use a shorter path (e.g. under /tmp or $XDG_RUNTIME_DIR)",
        )
    if not _parent_writable(path.parent):
        return CheckResult(
            "socket",
            "fail",
            f"socket parent directory not writable: {path.parent}",
            fix="create it / choose a writable location (--socket)",
        )
    if path.is_dir():
        return CheckResult(
            "socket",
            "fail",
            f"socket path is a directory: {s}",
            fix="remove the directory or choose a socket file path (--socket)",
        )
    if path.is_symlink() and not path.exists():
        return CheckResult(
            "socket",
            "warn",
            f"broken symlink at socket path {s} (will be replaced)",
        )
    if path.exists():
        probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        probe.settimeout(0.5)
        try:
            probe.connect(s)
        except ConnectionRefusedError:
            return CheckResult(
                "socket",
                "warn",
                f"stale socket file at {s} (nothing listening — it will be replaced)",
            )
        except OSError as exc:
            return CheckResult("socket", "warn", f"socket probe failed at {s}: {exc}")
        else:
            return CheckResult(
                "socket",
                "warn",
                f"a daemon is already listening on {s}",
                fix="stop the other instance, or pass a different --socket",
            )
        finally:
            probe.close()
    return CheckResult("socket", "ok", f"{s} — parent writable, {s_bytes} bytes (≤ {_SOCKET_PATH_LIMIT})")


_ARECORD_CARD_RE = re.compile(r"^card\s+(\d+):\s*(.+?),\s*device\s+(\d+):")
_VIRTUAL_ALSA_PREFIXES = frozenset({"default", "sysdefault", "pulse", "pipewire", "dsnoop", "dmix", "null"})
_UNSET = object()


def parse_arecord_list(text: str) -> list[tuple[int, str, int]]:
    """Parse ``arecord -l`` output → [(card, name, device), …] (capture devices)."""
    out: list[tuple[int, str, int]] = []
    for line in text.splitlines():
        m = _ARECORD_CARD_RE.match(line.strip())
        if m:
            out.append((int(m.group(1)), m.group(2).strip(), int(m.group(3))))
    return out


def check_alsa(cfg: DoctorConfig, *, settings: Any = _UNSET) -> CheckResult:
    if platform.system() != "Linux":
        return CheckResult("alsa", "skip", f"non-Linux host ({platform.system()}) — ALSA enumeration is production-only")
    if shutil.which("arecord") is None:
        return CheckResult(
            "alsa",
            "fail",
            "arecord not on PATH — ALSA capture impossible (B3 mechanism)",
            fix="sudo apt install alsa-utils",
        )
    try:
        proc = subprocess.run(["arecord", "-l"], capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError) as exc:
        return CheckResult("alsa", "fail", f"arecord -l failed: {exc}")
    if proc.returncode != 0:
        tail = (proc.stderr or proc.stdout or "").strip().splitlines()
        return CheckResult(
            "alsa",
            "fail",
            f"arecord -l exited {proc.returncode}: {tail[-1] if tail else '(no output)'}",
        )
    devices = parse_arecord_list(proc.stdout)
    if not devices:
        return CheckResult(
            "alsa",
            "fail",
            "no ALSA capture devices enumerated",
            fix="plug in the USB sound card / enable the I2S codec, then re-check",
        )
    summary = ", ".join(f"card {c}: {n}" for c, n, _ in devices[:4])
    if len(devices) > 4:
        summary += f", … ({len(devices)} total)"
    # Configured audio_device: verify hw/plughw specs against enumerated devices;
    # virtual/alias specs ('default', 'sysdefault', 'pulse', …) are always valid.
    audio_device: str | None = None
    if settings is _UNSET:
        from atcaption_daemon.settings import SettingsStore

        settings_path = Path(cfg.settings_path) if cfg.settings_path else default_settings_path()
        if settings_path.is_file():
            audio_device = SettingsStore(settings_path).load().audio_device
    elif settings is not None:
        audio_device = getattr(settings, "audio_device", None)

    if audio_device:
        prefix = audio_device.split(":", 1)[0].strip().lower()
        if prefix in _VIRTUAL_ALSA_PREFIXES:
            pass
        else:
            m_num = re.match(r"^(?:hw|plughw):(\d+)(?:,(\d+))?$", audio_device.strip(), re.IGNORECASE)
            if m_num:
                card = int(m_num.group(1))
                dev = int(m_num.group(2)) if m_num.group(2) is not None else None
                cards = {c for c, _, _ in devices}
                if card not in cards:
                    return CheckResult(
                        "alsa",
                        "warn",
                        f"settings.audio_device '{audio_device}' refers to card {card}, not enumerated ({summary})",
                        fix="check the card number (arecord -l) or set audio_device to 'default'",
                    )
                if dev is not None and (card, dev) not in {(c, d) for c, _, d in devices}:
                    return CheckResult(
                        "alsa",
                        "warn",
                        f"settings.audio_device '{audio_device}' refers to card {card} device {dev}, not enumerated ({summary})",
                        fix="check card,device with arecord -l or set audio_device to 'default'",
                    )
            else:
                m_card = re.match(r"^(?:hw|plughw):CARD=([^,]+)", audio_device.strip(), re.IGNORECASE)
                if m_card:
                    want = m_card.group(1).strip().lower()
                    card_tokens = {
                        tok
                        for _, n, _ in devices
                        for tok in (n.lower(), n.split("[", 1)[0].strip().lower())
                    }
                    if want not in card_tokens:
                        return CheckResult(
                            "alsa",
                            "warn",
                            f"settings.audio_device '{audio_device}' refers to card '{m_card.group(1)}', not enumerated ({summary})",
                        )
                else:
                    names = {n for _, n, _ in devices}
                    if not any(n in audio_device or audio_device in n for n in names):
                        return CheckResult(
                            "alsa",
                            "warn",
                            f"settings.audio_device '{audio_device}' does not obviously match any enumerated card ({summary})",
                        )
    return CheckResult("alsa", "ok", f"{len(devices)} capture device(s) — {summary}")


def check_version(
    cfg: DoctorConfig,
    manifest_path: Path | None,
    manifest: dict[str, Any],
    *,
    fallback_version: str | None = None,
) -> CheckResult:
    model_path = Path(cfg.model) if cfg.model else DEFAULT_MODEL
    fallback = fallback_version if fallback_version is not None else version_string(model_path)
    if manifest_path is None:
        if cfg.version_path is not None:
            return CheckResult(
                "version",
                "warn",
                f"specified VERSION manifest not found: {cfg.version_path} — identity from git: {fallback}",
                fix="pass a valid --version-file or generate dist/VERSION via deploy/version.py",
            )
        return CheckResult(
            "version",
            "warn",
            f"no VERSION manifest — identity from git: {fallback}",
            fix="staging emits dist/VERSION (deploy/version.py); set $ATCAPTION_VERSION on installed systems",
        )
    if not manifest:
        return CheckResult(
            "version",
            "warn",
            f"VERSION manifest unreadable/corrupt ({manifest_path}) — identity from git: {fallback}",
            fix="regenerate dist/VERSION via deploy/version.py",
        )
    vs = manifest.get("version_string") or fallback
    git = _as_dict(manifest.get("git"))
    sha = git.get("short_sha") or "?"
    dirty = "-dirty" if git.get("dirty") else ""
    model_ver = _as_dict(manifest.get("model")).get("version") or "?"
    return CheckResult(
        "version",
        "ok",
        f"{vs} (git {sha}{dirty}, model {model_ver}; manifest {manifest_path})",
    )


def check_gdl90(cfg: DoctorConfig, *, settings: Any = _UNSET) -> CheckResult:
    """Warn-only probe for a Stratux / ``gen_gdl90`` UDP stream."""
    from atcaption_daemon.gdl90 import (
        DEFAULT_GDL90_HOST,
        DEFAULT_GDL90_PORT,
        iter_frames,
        parse_gdl90_addr,
    )

    host = DEFAULT_GDL90_HOST
    port = DEFAULT_GDL90_PORT
    if cfg.gdl90_addr is not None:
        try:
            parsed = parse_gdl90_addr(cfg.gdl90_addr)
        except ValueError as exc:
            return CheckResult("gdl90", "warn", f"invalid GDL 90 address ({exc})")
        if parsed is None:
            return CheckResult("gdl90", "skip", "GDL 90 disabled (--gdl90-addr off)")
        host, port = parsed
    else:
        loaded = None if settings is _UNSET else settings
        if settings is _UNSET:
            from atcaption_daemon.settings import SettingsStore

            settings_path = Path(cfg.settings_path) if cfg.settings_path else default_settings_path()
            if settings_path.is_file():
                loaded = SettingsStore(settings_path).load()
        if loaded is not None:
            if not getattr(loaded, "gdl90_enabled", True):
                return CheckResult("gdl90", "skip", "GDL 90 disabled in settings")
            host = getattr(loaded, "gdl90_host", DEFAULT_GDL90_HOST)
            port = int(getattr(loaded, "gdl90_port", DEFAULT_GDL90_PORT))

    if cfg.quick:
        return CheckResult("gdl90", "ok", f"udp://{host}:{port} configured (live probe skipped: --quick)")

    probe_sec = max(0.05, float(cfg.gdl90_probe_sec))
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        reuse_port = getattr(socket, "SO_REUSEPORT", None)
        if reuse_port is not None:
            try:
                sock.setsockopt(socket.SOL_SOCKET, reuse_port, 1)
            except OSError:
                pass
        sock.bind((host, port))
        deadline = time.monotonic() + probe_sec
        while True:
            rem = deadline - time.monotonic()
            if rem <= 0:
                break
            sock.settimeout(rem)
            try:
                data, _ = sock.recvfrom(4096)
            except socket.timeout:
                break
            if any(True for _ in iter_frames(data)):
                return CheckResult("gdl90", "ok", f"udp://{host}:{port} — live GDL 90 feed detected")
    except OSError as exc:
        return CheckResult(
            "gdl90",
            "warn",
            f"udp://{host}:{port} — probe unavailable ({exc}); manual airport fallback works",
        )
    finally:
        sock.close()

    return CheckResult(
        "gdl90",
        "warn",
        f"udp://{host}:{port} — no GDL 90 packets seen in {probe_sec:g}s (Stratux offline; manual airport fallback works)",
        fix="start Stratux gen_gdl90 or set airport manually in Settings",
    )


# ---------------------------------------------------------------------------
# runner + report
# ---------------------------------------------------------------------------


def run_doctor(cfg: DoctorConfig | None = None) -> DoctorReport:
    """Run every check; never raises (a crashing check becomes a fail)."""
    cfg = cfg or DoctorConfig()
    report = DoctorReport(
        host=f"{platform.system()} {platform.release()} · {platform.machine()} · CPython {platform.python_version()}"
    )
    manifest_path = _find_version_manifest(cfg)
    manifest = _load_version_manifest(manifest_path)
    model_path = Path(cfg.model) if cfg.model else DEFAULT_MODEL
    fallback_version: str | None = None
    manifest_vs = manifest.get("version_string")
    if manifest_vs:
        report.version_line = str(manifest_vs)
    else:
        fallback_version = version_string(model_path)
        report.version_line = fallback_version

    loaded_settings: list[Any] = [None]

    def _run_settings() -> CheckResult:
        res, loaded = _check_settings_and_load(cfg)
        loaded_settings[0] = loaded
        return res

    checks: list[tuple[str, Any]] = [
        ("python", lambda: check_python()),
        ("model", lambda: check_model(cfg, manifest)),
        ("crispasr", lambda: check_crispasr(cfg, manifest)),
        ("hotwords", lambda: check_hotwords(cfg)),
        ("airports", lambda: check_airports(cfg)),
        ("settings", _run_settings),
        ("socket", lambda: check_socket(cfg)),
        ("alsa", lambda: check_alsa(cfg, settings=loaded_settings[0])),
        ("gdl90", lambda: check_gdl90(cfg, settings=loaded_settings[0])),
        ("version", lambda: check_version(cfg, manifest_path, manifest, fallback_version=fallback_version)),
    ]
    for name, fn in checks:
        try:
            result = fn()
        except Exception as exc:  # noqa: BLE001 — doctor is a diagnostic: report, never crash
            result = CheckResult(name, "fail", f"internal error during check: {exc!r}")
        if result.name != name:  # defensive: keep the declared order/labels
            result = CheckResult(name, result.status, result.detail, result.fix)
        report.results.append(result)
    return report


_STATUS_ICON = {"ok": "ok", "warn": "WARN", "fail": "FAIL", "skip": "skip"}


def format_doctor_report(report: DoctorReport) -> str:
    """Human-readable report (stdout)."""
    width = max((len(r.name) for r in report.results), default=8)
    lines = [
        "atcaption doctor — environment self-check (§11.4)",
        f"  host      : {report.host}",
        f"  version   : {report.version_line}",
    ]
    for r in report.results:
        lines.append(f"  {_STATUS_ICON[r.status]:<8} {r.name:<{width}} : {r.detail}")
        if r.fix and r.status in ("warn", "fail"):
            lines.append(f"           {'':<{width}}   fix: {r.fix}")
    c = report.counts()
    verdict = "FAIL" if c["fail"] else "PASS"
    lines.append(
        f"  {len(report.results)} checks: {c['ok']} ok · {c['warn']} warn · "
        f"{c['skip']} skip · {c['fail']} fail — {verdict} (exit {report.exit_code})"
    )
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def build_doctor_parser():
    p = argparse.ArgumentParser(
        prog="atcaption-doctor",
        description=(
            "Environment self-check (§11.4): model + checksum, crispasr binary, hotword files, "
            "airport index, settings, socket path, ALSA enumeration (production), VERSION string. "
            "Exit 0 when no check fails."
        ),
    )
    p.add_argument("--model", type=Path, default=None, help="model GGUF (default: releases/model/model-q8_0.gguf)")
    p.add_argument("--crispasr-bin", type=Path, default=None, help="crispasr binary (default: resolve)")
    p.add_argument("--config", type=Path, default=None, help="settings JSON (default: user config)")
    p.add_argument("--socket", type=Path, default=None, help="IPC socket path (default: platform default)")
    p.add_argument("--config-dir", type=Path, default=None, help="hotword/airport config directory (default: repo config/)")
    p.add_argument("--atcaption-src", type=Path, default=None, help="source dir of shared atcaption package (B10)")
    p.add_argument("--gdl90-addr", default=None, help="GDL 90 UDP address to probe (host:port or 'off')")
    p.add_argument("--version-file", type=Path, default=None, help="VERSION manifest (default: discovery)")
    p.add_argument(
        "--quick",
        action="store_true",
        help="skip the slow parts (model sha256, crispasr --version probe, crispasr sha256)",
    )
    p.add_argument(
        "--json",
        action="store_true",
        help="emit machine-readable JSON instead of the human-readable report",
    )
    return p


def doctor_main(argv: list[str] | None = None) -> int:
    args = build_doctor_parser().parse_args(argv)
    if args.atcaption_src is not None:
        os.environ["ATCAPTION_SRC"] = str(args.atcaption_src)
    cfg = DoctorConfig(
        model=args.model,
        crispasr_bin=args.crispasr_bin,
        settings_path=args.config,
        socket_path=args.socket,
        config_dir=args.config_dir,
        atcaption_src=args.atcaption_src,
        gdl90_addr=args.gdl90_addr,
        version_path=args.version_file,
        quick=args.quick,
    )
    report = run_doctor(cfg)
    if args.json:
        print(json.dumps(report.to_json(), indent=2, ensure_ascii=False))
    else:
        print(format_doctor_report(report))
    return report.exit_code


if __name__ == "__main__":
    sys.exit(doctor_main())