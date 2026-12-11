"""ATCaption cockpit daemon.

Owns audio capture, the energy gate, ``crispasr --server`` supervision,
hotword-overlay management, diagnostic logging, and the Unix-socket IPC
server described in ``frontend/REQUIREMENTS.md`` §5–§9.

The Flutter UI (``frontend/app/``) is a thin client: it never touches audio
or the model directly (§7).
"""

__version__ = "0.1.0"
