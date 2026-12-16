"""Energy gate + utterance segmentation (REQUIREMENTS §6.3, task P1.2).

Threshold check — not a neural model: negligible CPU cost, and because it only
*skips feeding* during silence (never cuts or reshapes speech audio) it
carries no WER risk. Silero VAD is deliberately not used (PRD §2.1 measured
it worse on this stack; §14 Q1).

Mechanism:
* RMS per frame (frames are 30 ms by the §7.3 AudioSource contract),
  normalized to 0..1 (s16 full scale = 1.0).
* **Open:** ``min_speech_ms`` of consecutive frames at/above ``threshold``
  (the user-adjustable *squelch*, §4 #6). ``pre_roll_ms`` of audio before the
  first voiced frame is included so phoneme onsets aren't clipped.
* **Close:** ``hangover_ms`` of trailing silence closes the utterance; that
  trailing silence is included in the segment (it was fed to the model).

The gate is **frame-count deterministic** (no wall-clock inside): identical
frame sequences always produce identical segments, which is what makes the
harness's fast-pacing regression runs reproducible (§11.2). The pipeline maps
frame indices to UTC timestamps.

Runtime-adjustable via ``set_threshold()`` (the ``set_squelch`` command, §7.1)
and discardable via ``reset()`` (pause semantics, Q7/B7).
"""

from __future__ import annotations

import array
import math
import sys
import warnings
from collections import deque
from dataclasses import dataclass
from typing import Iterator

from atcaption_daemon.audio.base import SAMPLE_WIDTH

try:
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", DeprecationWarning)
        import audioop as _audioop
except ImportError:  # pragma: no cover — Python 3.13+ fallback
    _audioop = None

__all__ = ["EnergyGate", "UtteranceSegment", "rms_normalized"]


def rms_normalized(frame: bytes) -> float:
    """RMS of an s16le frame, normalized so full scale = 1.0."""
    n_bytes = len(frame) - len(frame) % SAMPLE_WIDTH
    if n_bytes == 0:
        return 0.0
    if _audioop is not None and sys.byteorder == "little":
        return _audioop.rms(frame[:n_bytes], SAMPLE_WIDTH) / 32768.0
    a = array.array("h")
    a.frombytes(frame[:n_bytes])
    if sys.byteorder != "little":  # pragma: no cover — targets are LE
        a.byteswap()
    # sum of squares in integer space, then integer sqrt to match audioop.rms
    # truncation across Python 3.11/3.12 and 3.13+ uniformly.
    ss = 0
    for s in a:
        ss += s * s
    return math.isqrt(ss // len(a)) / 32768.0


@dataclass(frozen=True, slots=True)
class UtteranceSegment:
    """A completed gated utterance.

    ``start_frame``/``end_frame`` index the input frame stream (end exclusive);
    ``start_sec``/``duration_sec`` derive from them via ``frame_sec``. The
    pipeline converts these to UTC when building IPC events.
    """

    pcm: bytes
    start_frame: int
    end_frame: int
    peak_rms: float
    voiced_frames: int
    frame_sec: float = 0.030

    @property
    def start_sec(self) -> float:
        return self.start_frame * self.frame_sec

    @property
    def duration_sec(self) -> float:
        return (self.end_frame - self.start_frame) * self.frame_sec


class EnergyGate:
    """Pluggable silence gate (§6.3). Feed frames; get completed utterances."""

    def __init__(
        self,
        *,
        threshold: float = 0.0063,
        min_speech_ms: int = 400,
        hangover_ms: int = 550,
        pre_roll_ms: int = 150,
        frame_ms: int = 30,
        max_utterance_sec: float | None = 35.0,
    ) -> None:
        if not 0.0 < threshold <= 1.0:
            raise ValueError(f"threshold must be in (0, 1] (normalized RMS), got {threshold}")
        if min_speech_ms < frame_ms:
            raise ValueError("min_speech_ms must be >= frame_ms")
        if max_utterance_sec is not None and max_utterance_sec < min_speech_ms / 1000.0:
            raise ValueError("max_utterance_sec must be >= min_speech_ms / 1000.0")
        self._threshold = float(threshold)
        self.frame_ms = frame_ms
        self.min_frames = max(1, round(min_speech_ms / frame_ms))
        self.hangover_frames = max(0, round(hangover_ms / frame_ms))
        self.pre_roll_frames = max(0, round(pre_roll_ms / frame_ms))
        self.max_frames: int | None = (
            max(1, round(max_utterance_sec * 1000.0 / frame_ms))
            if max_utterance_sec is not None
            else None
        )

        self._frame_index = 0  # count of frames pushed (deterministic clock)
        self._state = "closed"
        self._voiced_run = 0  # consecutive voiced frames while closed (open trigger)
        self._silent_run = 0  # consecutive silent frames while open (close trigger)
        self._utter: list[bytes] = []  # frames accumulated for the open utterance
        self._utter_start = 0  # first frame index of the open utterance
        self._utter_peak = 0.0
        self._utter_voiced = 0
        self._recent: deque[tuple[int, bytes, float]] = deque(
            # Must cover the whole min-speech run + pre-roll: the gate opens
            # only after min_frames consecutive voiced frames, and the
            # utterance must still include the audio from the FIRST voiced
            # frame plus pre_roll_frames before it.
            maxlen=self.min_frames + self.pre_roll_frames
        )

    # -- public API ------------------------------------------------------------

    @property
    def threshold(self) -> float:
        return self._threshold

    def set_threshold(self, threshold: float) -> None:
        """Adjust squelch at runtime (§7.1 ``set_squelch``)."""
        if not 0.0 < threshold <= 1.0:
            raise ValueError(f"threshold must be in (0, 1] (normalized RMS), got {threshold}")
        self._threshold = float(threshold)

    @property
    def state(self) -> str:
        """``closed`` | ``open`` — for status events (§7.1)."""
        return self._state

    @property
    def frames_pushed(self) -> int:
        return self._frame_index

    def reset(self) -> None:
        """Discard any partial utterance and gate state (pause, Q7/B7)."""
        self._state = "closed"
        self._voiced_run = 0
        self._silent_run = 0
        self._utter = []
        self._utter_start = 0
        self._utter_peak = 0.0
        self._utter_voiced = 0
        self._recent.clear()

    def push(self, frame: bytes) -> Iterator[UtteranceSegment]:
        """Feed one frame; yield any utterance completed by it (0 or 1)."""
        if not frame:
            return iter(())
        rms = rms_normalized(frame)
        idx = self._frame_index
        self._frame_index += 1
        voiced = rms >= self._threshold

        if self._state == "closed":
            self._recent.append((idx, frame, rms))
            if voiced:
                self._voiced_run += 1
                if self._voiced_run >= self.min_frames:
                    # Open: the utterance starts at the beginning of the
                    # pre-roll buffer (audio before the first voiced frame).
                    self._utter = [f for _, f, _ in self._recent]
                    self._utter_start = self._recent[0][0]
                    self._utter_peak = max(r for _, _, r in self._recent)
                    self._utter_voiced = self._voiced_run
                    self._silent_run = 0
                    self._state = "open"
                    self._recent.clear()
            else:
                self._voiced_run = 0
            return iter(())

        # state == "open"
        self._utter.append(frame)
        if rms > self._utter_peak:
            self._utter_peak = rms
        if voiced:
            self._utter_voiced += 1
            self._silent_run = 0
        else:
            self._silent_run += 1
            if self._silent_run >= self.hangover_frames:
                seg = self._finish_utterance()
                return iter((seg,))
        if self.max_frames is not None and len(self._utter) >= self.max_frames:
            seg = self._finish_utterance()
            return iter((seg,))
        return iter(())

    def flush(self) -> UtteranceSegment | None:
        """Force-close an open utterance (end of stream / pause-with-finalize,
        B7). Returns None when closed."""
        if self._state != "open":
            return None
        return self._finish_utterance()

    # -- internals ---------------------------------------------------------------

    def _finish_utterance(self) -> UtteranceSegment:
        seg = UtteranceSegment(
            pcm=b"".join(self._utter),
            start_frame=self._utter_start,
            end_frame=self._frame_index,
            peak_rms=self._utter_peak,
            voiced_frames=self._utter_voiced,
            frame_sec=self.frame_ms / 1000.0,
        )
        # Back to closed; keep the just-ended utterance's tail out of pre-roll
        # (trailing hangover silence must not bleed into the next utterance).
        self._state = "closed"
        self._utter = []
        self._utter_start = 0
        self._utter_peak = 0.0
        self._utter_voiced = 0
        self._voiced_run = 0
        self._silent_run = 0
        self._recent.clear()
        return seg
