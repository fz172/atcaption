"""Audio source abstraction (REQUIREMENTS §7.3) — the ONE platform seam.

Everything downstream of an :class:`AudioSource` (energy gate → segmentation →
transcriber → guard → normalize → IPC) is identical between production
(Pi) and development (macOS); only the source implementation differs:

* ``AlsaLiveSource``  — Raspberry Pi production capture (P1.12)
* ``FileReplaySource`` — any platform; WAV files emitted as if streamed

Frame contract: **16 kHz, mono, signed 16-bit little-endian PCM** (§5 — the
training-dataset spec; no resampling downstream). Sources emit uniform
frames of ``FRAME_BYTES`` except possibly the last, which may be shorter.
"""

from __future__ import annotations

import abc
from typing import Callable, Iterator

SAMPLE_RATE = 16_000
CHANNELS = 1
SAMPLE_WIDTH = 2  # bytes per sample (s16le)

#: Recommended gate frame size: 30 ms (§6.3) → 480 samples → 960 bytes.
FRAME_MS = 30
FRAME_SAMPLES = SAMPLE_RATE * FRAME_MS // 1000  # 480
FRAME_BYTES = FRAME_SAMPLES * SAMPLE_WIDTH  # 960


class AudioSource(abc.ABC):
    """A stream of 16 kHz mono s16le frames.

    Lifecycle: ``open()`` → iterate ``frames()`` → ``close()`` (also usable
    as a context manager). ``frames()`` is a pull-based generator: the
    consumer drives it. Optional ``pause()`` / ``resume()`` hooks let live
    hardware sources halt capture cleanly while paused so no stale buffered
    audio replays on resume.

    **Device diagnostics (§5, §9):** sources that monitor hardware (levels,
    clipping, overruns, restarts) report through :attr:`diagnostics_hook` —
    the runtime installs a hook that fans out to the UI (``diagnostics``
    frame) and the diagnostic event log. Hook calls must never raise.
    """

    #: ``(level, msg)`` sink — level is ``"info"|"warn"|"error"``. The runtime
    #: sets this before ``open()``; ``None`` means nobody is listening.
    diagnostics_hook: Callable[[str, str], None] | None = None

    def _diag(self, level: str, msg: str) -> None:
        """Emit one device diagnostic (swallows hook errors — capture lives on)."""
        hook = self.diagnostics_hook
        if hook is None:
            return
        try:
            hook(level, msg)
        except Exception:  # noqa: BLE001 — a broken sink must not kill capture
            pass

    @abc.abstractmethod
    def open(self) -> None:
        """Prepare the source (open files/devices). Idempotent."""

    @abc.abstractmethod
    def frames(self) -> Iterator[bytes]:
        """Yield s16le PCM frames. All frames are FRAME_BYTES except possibly
        the last, which may be shorter (end of stream)."""

    @abc.abstractmethod
    def close(self) -> None:
        """Release resources. Idempotent."""

    def pause(self) -> None:
        """Optional hook when capture pauses (e.g. halt live device capture so
        no stale audio accumulates). Default is a no-op."""

    def resume(self) -> None:
        """Optional hook when capture resumes after ``pause()``. Default is a no-op."""

    # -- context manager ----------------------------------------------------

    def __enter__(self) -> AudioSource:
        self.open()
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    # -- introspection (diagnostics / doctor) --------------------------------

    def describe(self) -> str:
        return f"{type(self).__name__}({SAMPLE_RATE} Hz, {CHANNELS} ch, s16le)"
