"""Audio source abstraction (REQUIREMENTS §7.3)."""

from atcaption_daemon.audio.base import (
    FRAME_BYTES,
    FRAME_MS,
    FRAME_SAMPLES,
    SAMPLE_RATE,
    AudioSource,
)
from atcaption_daemon.audio.file_replay import FileReplaySource

__all__ = [
    "FRAME_BYTES",
    "FRAME_MS",
    "FRAME_SAMPLES",
    "SAMPLE_RATE",
    "AudioSource",
    "FileReplaySource",
]
