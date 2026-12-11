"""Output pipeline (REQUIREMENTS §6.5, task P1.7).

Re-exports the guard→normalize finals path (:mod:`atcaption_daemon.pipeline.output`).
"""

from atcaption_daemon.pipeline.output import (
    ProcessedTranscript,
    process_final,
    process_partial,
)

__all__ = ["ProcessedTranscript", "process_final", "process_partial"]
