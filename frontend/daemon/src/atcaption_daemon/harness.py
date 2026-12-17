"""``atcaption-harness`` — the headless test harness (REQUIREMENTS §11.2, task P2.1).

Drives the *real* runtime (capture → gate → STT → output) over WAV material —
individual files, whole directories, or playlists simulating a continuous
"flight session" — and emits the §7.1 wire-format events so the real Flutter UI
(or ``jq``, or the P2.3 regression suite) can consume the run unmodified.

Examples::

    # 10 committed assets at full speed, wire events + transcript log to disk
    atcaption-harness frontend/daemon/tests/assets/atc --pacing fast \\
        --events-out out/events.jsonl --transcript-out out/transcripts.jsonl

    # a flight session at 1× real time, live UI attached
    atcaption-harness session_dir/ --socket /tmp/atc/daemon.sock

    # gate exercise: 0.6 s noise pads around the material
    atcaption-harness clip.wav --pad-sec 0.6 --pad-noise 0.005 --seed 7

    # P2.3 deterministic regression suite (diff stored goldens, WER gate)
    atcaption-harness regress [--manifest M.json] [--max-wer 0.07] [--update]

Inputs (resolved in order, duplicates kept — a session may repeat a clip):

* ``*.wav`` — 16 kHz mono preferred; other rates/formats-as-WAV are ingested
  and resampled (:func:`~atcaption_daemon.audio.wav_io.load_pcm16k_mono`),
* a directory — all ``*.wav`` inside it, sorted by name (flat, deterministic),
* a playlist (``.txt``/``.m3u``/``.lst``) — one path per line, ``#`` comments
  allowed, relative paths resolved against the playlist's directory.

Pacing: ``--pacing 1.0`` (default) replays at wall-clock pace so the gate,
hangover, and per-utterance latency behave exactly as in production;
``--pacing fast`` (or ``0``/``Nx``) runs as fast as the machine allows — the
batch-regression mode.

Outputs: ``--events-out FILE|-`` mirrors every runtime frame (``status``,
``transcript.*``, ``diagnostics``) as §7.1 JSONL (``-`` = stdout);
``--transcript-out FILE`` keeps only the ``transcript.*`` frames; ``--socket``
additionally serves the live IPC contract (state pushes + commands), so a UI
attaches exactly as it would to the daemon. IPC-level frames (``state``/
``ack``) belong to the socket, not the event log.

The run is headless and one-shot: it exits when the source ends and the
inference queue has drained. ``--strict`` turns any error-level frame
(``status: error`` / ``diagnostics: error``) into a non-zero exit — CI use.

Pure stdlib — §12.4.
"""

from __future__ import annotations

import argparse
import logging
import math
import statistics
import sys
import tempfile
import threading
import time
import wave
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Sequence

from atcaption_daemon.audio.base import AudioSource
from atcaption_daemon.audio.file_replay import FileReplaySource
from atcaption_daemon.hotwords.stack import HotwordStackManager
from atcaption_daemon.ipc.contract import encode_frame
from atcaption_daemon.ipc.server import IpcServer
from atcaption_daemon.latency import LatencyCollector, format_summary_section
from atcaption_daemon.launch import (
    SttStack,
    build_stt_stack,
    default_settings_path,
)
from atcaption_daemon.runtime import DaemonRuntime
from atcaption_daemon.settings import SettingsStore

__all__ = [
    "HarnessConfig",
    "HarnessError",
    "HarnessResult",
    "build_parser",
    "main",
    "parse_pacing",
    "read_playlist",
    "resolve_inputs",
    "run_harness",
]

_LOG = logging.getLogger("atcaption_daemon.harness")

_PLAYLIST_SUFFIXES = {".txt", ".m3u", ".m3u8", ".lst", ".cue"}
_AUDIO_SUFFIX = ".wav"


class HarnessError(Exception):
    """Bad input/arguments — reported as a clean CLI error, not a traceback."""


# ---------------------------------------------------------------------------
# input resolution
# ---------------------------------------------------------------------------


def read_playlist(path: Path) -> list[Path]:
    """One path per line; ``#`` comments and blank lines skipped; relative
    paths resolved against the playlist's own directory."""
    base = path.parent
    out: list[Path] = []
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError as exc:
        raise HarnessError(f"cannot read playlist {path}: {exc}") from exc
    for lineno, raw in enumerate(lines, 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        p = Path(line)
        out.append(p if p.is_absolute() else base / p)
    if not out:
        raise HarnessError(f"playlist {path} contains no entries")
    return out


def resolve_inputs(paths: Sequence[str | Path]) -> list[Path]:
    """Expand CLI input args (files / directories / playlists) to a flat,
    ordered list of existing WAV paths."""
    if not paths:
        raise HarnessError("no input: pass WAV files, a directory, or a playlist")
    out: list[Path] = []
    for arg in paths:
        p = Path(arg)
        if p.is_dir():
            found = sorted(q for q in p.iterdir() if q.suffix.lower() == _AUDIO_SUFFIX)
            if not found:
                raise HarnessError(f"directory {p} contains no {_AUDIO_SUFFIX} files")
            out.extend(found)
        elif p.is_file() and p.suffix.lower() in _PLAYLIST_SUFFIXES:
            out.extend(read_playlist(p))
        elif p.is_file() and p.suffix.lower() == _AUDIO_SUFFIX:
            out.append(p)
        elif p.is_file():
            raise HarnessError(
                f"unsupported input '{p}' (expected {_AUDIO_SUFFIX}, a directory, "
                f"or a playlist {'/'.join(sorted(_PLAYLIST_SUFFIXES))})"
            )
        else:
            raise HarnessError(f"input not found: {p}")
    if not out:
        raise HarnessError("no audio inputs resolved")
    # Validate playlist entries (and anything else that slipped through) now —
    # failing after the STT server has booted would waste seconds.
    missing = sorted({str(p) for p in out if not p.is_file()})
    if missing:
        raise HarnessError("input file(s) not found: " + ", ".join(missing))
    return out


def audio_duration_sec(paths: Sequence[Path]) -> float:
    """Total duration from WAV headers (rate-independent; pads/gaps added by
    the caller). Unreadable headers count as 0 — the run itself re-validates."""
    total = 0.0
    for p in paths:
        try:
            with wave.open(str(p)) as w:
                rate = w.getframerate()
                total += w.getnframes() / rate if rate else 0.0
        except (OSError, wave.Error, EOFError):
            continue
    return total


# ---------------------------------------------------------------------------
# pacing
# ---------------------------------------------------------------------------


def parse_pacing(value: str) -> float | None:
    """``fast``/``0``/``0x`` → None (as fast as possible); ``Nx``/number → N.

    Negative or unparsable values raise :class:`HarnessError`.
    """
    v = value.strip().lower()
    if v in ("fast", "0", "0x", "0.0"):
        return None
    if v.endswith("x"):
        v = v[:-1]
    try:
        n = float(v)
    except ValueError:
        raise HarnessError(f"invalid pacing '{value}' (use 'fast', a number, or 'Nx')") from None
    if not math.isfinite(n) or n < 0:
        raise HarnessError(f"invalid pacing '{value}' (must be finite and >= 0)")
    return None if n == 0 else n


# ---------------------------------------------------------------------------
# config + result
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class HarnessConfig:
    inputs: tuple[Path, ...]
    pacing: float | None = 1.0
    pad_sec: float = 0.0
    pad_noise_amp: float | None = None
    gap_sec: float = 0.0
    seed: int = 0
    events_out: Path | None = None
    transcript_out: Path | None = None
    socket_path: Path | None = None
    config_path: Path | None = None
    model: Path | None = None
    crispasr_bin: Path | None = None
    strict: bool = False
    #: Inference queue depth. None → auto-sized for batch replay (fast pacing
    #: makes capture outrun the STT worker; the production drop-oldest queue
    #: would silently lose regression data). See run_harness.
    queue_maxsize: int | None = None
    #: P2.2: per-utterance latency rows (JSONL) + summary (§11.2/§6.4).
    latency_out: Path | None = None


@dataclass(slots=True)
class HarnessResult:
    clips: int
    audio_sec: float
    pacing: float | None
    frames: int = 0
    finals: int = 0
    errors: int = 0
    warnings: int = 0
    drops: int = 0
    latency_ms: list[int] = field(default_factory=list)
    wall_sec: float = 0.0
    error_msgs: list[str] = field(default_factory=list)
    #: P2.2: run-level latency statistics (populated when latency_out is set).
    latency_summary: dict = field(default_factory=dict)
    #: P2.3: text of every ``transcript.final`` frame, in emission order
    #: (the regression suite diffs these against the stored goldens).
    final_texts: list[str] = field(default_factory=list)


# ---------------------------------------------------------------------------
# event sinks
# ---------------------------------------------------------------------------


class _JsonlSink:
    """Thread-safe JSONL writer (one line per frame; flushed for ``tail -f``)."""

    def __init__(self, path: str | Path) -> None:
        self._lock = threading.Lock()
        self._count = 0
        if str(path) == "-":
            self._fh: Any = sys.stdout
            self._owned = False
        else:
            p = Path(path)
            p.parent.mkdir(parents=True, exist_ok=True)
            self._fh = p.open("w", encoding="utf-8")
            self._owned = True

    @property
    def count(self) -> int:
        return self._count

    def write(self, line: str) -> None:
        with self._lock:
            if self._fh is None:
                return
            self._fh.write(line + "\n")
            self._fh.flush()
            self._count += 1

    def close(self) -> None:
        with self._lock:
            if self._owned:
                self._fh.close()
            self._fh = None


# ---------------------------------------------------------------------------
# the run
# ---------------------------------------------------------------------------


def run_harness(
    cfg: HarnessConfig,
    *,
    stack: SttStack | None = None,
    source: AudioSource | None = None,
    logger: logging.Logger | None = None,
) -> HarnessResult:
    """Run the real runtime over ``cfg.inputs`` until the source ends.

    ``stack``/``source`` injection exists for tests (fake STT / scripted
    sources); production leaves both None and gets the supervised crispasr
    server + :class:`FileReplaySource`.
    """
    log = logger or _LOG
    own_stack = stack is None
    if own_stack:
        stack = build_stt_stack(model=cfg.model, crispasr_bin=cfg.crispasr_bin, logger=log)

    store = SettingsStore(cfg.config_path or default_settings_path())
    stacks = HotwordStackManager()
    src = source or FileReplaySource(
        list(cfg.inputs),
        pacing=cfg.pacing,
        gap_s=cfg.gap_sec,
        pad_sec=cfg.pad_sec,
        pad_noise_amp=cfg.pad_noise_amp,
        seed=cfg.seed,
    )

    events_sink = _JsonlSink(cfg.events_out) if cfg.events_out is not None else None
    transcript_sink = (
        _JsonlSink(cfg.transcript_out) if cfg.transcript_out is not None else None
    )

    result = HarnessResult(
        clips=len(cfg.inputs),
        audio_sec=audio_duration_sec(cfg.inputs)
        + 2 * cfg.pad_sec
        + cfg.gap_sec * max(0, len(cfg.inputs) - 1),
        pacing=cfg.pacing,
    )
    stats_lock = threading.Lock()

    def emit(frame: Any) -> None:
        """Runtime event sink: mirror wire frames + collect summary stats."""
        line = encode_frame(frame)
        if events_sink is not None:
            events_sink.write(line)
        ftype = getattr(frame, "TYPE", "")
        if transcript_sink is not None and ftype.startswith("transcript."):
            transcript_sink.write(line)
        with stats_lock:
            result.frames += 1
            if ftype == "transcript.final":
                result.finals += 1
                result.final_texts.append(getattr(frame, "text", ""))
                latency = getattr(frame, "latency_ms", None)
                if latency is not None:
                    result.latency_ms.append(int(latency))
            level = getattr(frame, "level", None)
            state = getattr(frame, "state", None)
            if ftype == "diagnostics" and level == "error":
                result.errors += 1
                result.error_msgs.append(getattr(frame, "msg", ""))
            elif ftype == "status" and state == "error":
                result.errors += 1
                result.error_msgs.append(getattr(frame, "detail", "") or "status: error")
            elif ftype == "diagnostics" and level == "warn":
                result.warnings += 1
                if "dropped the oldest" in getattr(frame, "msg", ""):
                    result.drops += 1

    # Batch pacing makes capture outrun the STT worker; the production
    # drop-oldest queue (maxsize 8) would then silently lose regression data.
    # Auto-size for replay headroom; --queue-maxsize overrides.
    queue_maxsize = cfg.queue_maxsize
    if queue_maxsize is None:
        queue_maxsize = max(256, 8 * len(cfg.inputs))

    # P2.2: per-utterance latency collection (§11.2/§6.4). Opt-in via
    # --latency-out; the runtime records rows only when a collector is attached.
    latency_col = LatencyCollector() if cfg.latency_out is not None else None

    logs_tmp = tempfile.TemporaryDirectory(prefix="atcaption-harness-logs-")

    runtime = DaemonRuntime(
        source=src,
        transcriber=stack.transcriber,
        settings_store=store,
        stack_manager=stacks,
        version=stack.version,
        on_server_down=stack.on_server_down,
        queue_maxsize=queue_maxsize,
        emit=emit,
        logger=log,
        logs_dir=Path(logs_tmp.name),
        gdl90_addr="off",
        latency=latency_col,
    )
    ipc: IpcServer | None = None
    if cfg.socket_path is not None:

        def on_command(client: Any, cmd: Any) -> None:
            reply = runtime.handle_command(client, cmd)
            if reply is not None:
                ipc.send(client, reply)  # noqa: PLW0640 — bound by the time commands flow

        ipc = IpcServer(
            cfg.socket_path,
            state_provider=runtime.build_state,
            on_command=on_command,
        )
        runtime.attach_ipc(ipc)

    t0 = time.monotonic()
    try:
        runtime.start()
        if ipc is not None:
            ipc.start()
        log.info(
            "harness running: %d clip(s), %.1f s audio, pacing %s",
            result.clips,
            result.audio_sec,
            "fast" if cfg.pacing is None else f"{cfg.pacing}x",
        )
        runtime.wait(exit_on_source_end=True)
    except KeyboardInterrupt:
        log.warning("interrupted")
    except Exception:
        log.exception("harness run failed")
        raise
    finally:
        result.wall_sec = time.monotonic() - t0
        runtime.stop()
        logs_tmp.cleanup()
        if latency_col is not None:
            # Dump after stop: wait() already drained the worker, but stop()
            # guarantees no straggler row can land mid-dump.
            result.latency_summary = latency_col.summary()
            try:
                latency_col.dump_jsonl(cfg.latency_out)
            except OSError:
                log.exception("latency JSONL dump failed")
        if ipc is not None:
            ipc.stop()
        if events_sink is not None:
            events_sink.close()
        if transcript_sink is not None:
            transcript_sink.close()
        if own_stack:
            stack.supervisor.stop()
    return result


def format_summary(res: HarnessResult, cfg: HarnessConfig) -> str:
    """Human-readable end-of-run summary (stdout)."""
    pace = "fast" if res.pacing is None else f"{res.pacing:g}x"
    lines = [
        f"atcaption-harness: {res.clips} clip(s), {res.audio_sec:.1f} s audio, pacing {pace}",
        f"  utterances : {res.finals} final(s), {res.errors} error(s), "
        f"{res.drops} dropped, {res.warnings} warning(s)",
    ]
    if not res.latency_summary and res.latency_ms and res.pacing is not None and 0.0 < res.pacing <= 1.0:
        lat = sorted(res.latency_ms)
        lines.append(
            f"  latency    : min {lat[0]} / median {int(statistics.median(lat))} / "
            f"max {lat[-1]} ms (submit→final)"
        )
    if res.latency_summary:
        # P2.2: per-utterance breakdown + §6.4 target comparison. Wall-clock
        # legs/verdict are only emitted at real-time pacing (see the section).
        lines.extend(format_summary_section(res.latency_summary, pacing=res.pacing))
    outs = []
    if cfg.events_out is not None:
        outs.append(f"events → {cfg.events_out}")
    if cfg.transcript_out is not None:
        outs.append(f"transcripts → {cfg.transcript_out}")
    if cfg.latency_out is not None:
        outs.append(f"latency → {cfg.latency_out}")
    if cfg.socket_path is not None:
        outs.append(f"socket → {cfg.socket_path}")
    if outs:
        lines.append("  outputs    : " + "; ".join(outs))
    lines.append(f"  frames     : {res.frames}")
    lines.append(f"  wall       : {res.wall_sec:.1f} s")
    for msg in res.error_msgs[:5]:
        lines.append(f"  ERROR      : {msg}")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="atcaption-harness",
        description=(
            "Headless ATCaption test harness (§11.2): replay WAV material through the "
            "real pipeline and emit §7.1 wire-format events. Subcommands: 'regress' "
            "runs the deterministic regression suite (P2.3); 'doctor' runs the "
            "environment self-check (§11.4)."
        ),
    )
    p.add_argument(
        "inputs",
        nargs="*",
        help="WAV files, directories (all *.wav inside, sorted), or playlists (.txt/.m3u/.lst)",
    )
    p.add_argument(
        "--pacing",
        default="1.0",
        help="1.0 = real time (default); 'fast' or 0 = as fast as possible; 'Nx' = N× real time",
    )
    p.add_argument("--pad-sec", type=float, default=0.0, help="silence/noise pad at head AND tail (s)")
    p.add_argument(
        "--pad-noise",
        type=float,
        default=None,
        metavar="AMP",
        help="pad noise amplitude 0..1 (default: silent pads) — §11.2 gate exercise",
    )
    p.add_argument("--gap-sec", type=float, default=0.0, help="pad between consecutive clips (s)")
    p.add_argument("--seed", type=int, default=0, help="seed for reproducible pad noise")
    p.add_argument(
        "--events-out",
        type=Path,
        default=None,
        metavar="FILE|-",
        help="mirror every runtime frame as §7.1 JSONL ('-' = stdout)",
    )
    p.add_argument(
        "--transcript-out",
        type=Path,
        default=None,
        metavar="FILE",
        help="JSONL log of transcript.* frames only",
    )
    p.add_argument(
        "--latency-out",
        type=Path,
        default=None,
        metavar="FILE",
        help="per-utterance latency rows (JSONL) + §6.4 summary (P2.2)",
    )
    p.add_argument(
        "--socket",
        type=Path,
        default=None,
        metavar="PATH",
        help="also serve the live IPC contract here (a Flutter UI attaches unmodified)",
    )
    p.add_argument("--config", type=Path, default=None, help="settings JSON (default: user config)")
    p.add_argument("--model", type=Path, default=None, help="model GGUF (default: config)")
    p.add_argument("--crispasr-bin", type=Path, default=None, help="crispasr binary path")
    p.add_argument(
        "--strict",
        action="store_true",
        help="exit non-zero if any error-level frame or dropped utterance occurred (CI use)",
    )
    p.add_argument(
        "--queue-maxsize",
        type=int,
        default=None,
        help="inference queue depth (default: auto — max(256, 8×clips) for batch replay)",
    )
    p.add_argument("--log-level", default="info", choices=("debug", "info", "warning", "error"))
    p.add_argument("--version", action="store_true", help="print version and exit")
    return p


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv and argv[0] == "regress":
        # P2.3: the regression suite is a subcommand of the harness CLI.
        from atcaption_daemon.regress import regress_main

        return regress_main(argv[1:])
    if argv and argv[0] == "doctor":
        # §11.4: doctor is the harness's final verification step.
        from atcaption_daemon.doctor import doctor_main

        return doctor_main(argv[1:])
    args = build_parser().parse_args(argv)
    if args.version:
        from atcaption_daemon import __version__

        print(f"atcaption-harness {__version__}")
        return 0
    logging.basicConfig(
        level=getattr(logging, args.log_level.upper(), logging.INFO),
        format="%(levelname)s %(name)s: %(message)s",
        stream=sys.stderr,
    )
    try:
        pacing = parse_pacing(args.pacing)
        inputs = tuple(resolve_inputs(args.inputs))
        if args.pad_noise is not None and not 0.0 <= args.pad_noise <= 1.0:
            raise HarnessError(f"--pad-noise must be in [0, 1], got {args.pad_noise}")
        if not math.isfinite(args.pad_sec) or not math.isfinite(args.gap_sec) or args.pad_sec < 0 or args.gap_sec < 0:
            raise HarnessError("--pad-sec and --gap-sec must be finite and >= 0")
        cfg = HarnessConfig(
            inputs=inputs,
            pacing=pacing,
            pad_sec=args.pad_sec,
            pad_noise_amp=args.pad_noise,
            gap_sec=args.gap_sec,
            seed=args.seed,
            events_out=args.events_out,
            transcript_out=args.transcript_out,
            latency_out=args.latency_out,
            socket_path=args.socket,
            config_path=args.config,
            model=args.model,
            crispasr_bin=args.crispasr_bin,
            strict=args.strict,
            queue_maxsize=args.queue_maxsize,
        )
        result = run_harness(cfg)
    except HarnessError as exc:
        print(f"atcaption-harness: error: {exc}", file=sys.stderr)
        return 2
    except Exception as exc:  # noqa: BLE001 — CLI: clean report, traceback already logged
        _LOG.exception("harness failed")
        print(f"atcaption-harness: error: {exc}", file=sys.stderr)
        return 1
    print(format_summary(result, cfg))
    if cfg.strict and (result.errors or result.drops):
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())