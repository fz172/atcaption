"""Speech-to-text runtime: crispasr server supervision + server-mode backend.

The model (Cohere Transcribe 2 Nano v7 LoRA, GGUF q8_0) is loaded **once** by
the supervised ``crispasr --server`` child and stays resident for the daemon's
lifetime (REQUIREMENTS §6.1, §14 Q11). The daemon never unloads/reloads it;
per-utterance hotwords ride on each ``POST /inference`` request instead.
"""

from atcaption_daemon.stt.server_backend import (
    InferenceError,
    InferenceTimeout,
    ServerTranscriber,
    ServerUnavailable,
    TranscriptSegment,
    TranscriptionResult,
)
from atcaption_daemon.stt.supervisor import (
    STATE_RESTARTING,
    STATE_READY,
    STATE_STARTING,
    STATE_STOPPED,
    STATE_STOPPING,
    CrispAsrServerSupervisor,
    ServerNotReady,
    ServerSpec,
)

__all__ = [
    "STATE_RESTARTING",
    "STATE_READY",
    "STATE_STARTING",
    "STATE_STOPPED",
    "STATE_STOPPING",
    "CrispAsrServerSupervisor",
    "InferenceError",
    "InferenceTimeout",
    "ServerNotReady",
    "ServerSpec",
    "ServerTranscriber",
    "ServerUnavailable",
    "TranscriptSegment",
    "TranscriptionResult",
]
