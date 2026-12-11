"""ATCaption training-only code: LoRA training, export, dataset packaging,
audio segmentation, draft labeling, benchmark evaluation, and the audit UI.

This package is development-time only. It is intentionally NOT part of the
installable ``atcaption`` shared package — production / Raspberry Pi
deployments ship ``src/atcaption`` (shared runtime) + ``frontend/`` and never
import this package.

The package is installed editable (``uv pip install -e training/ --no-deps``)
into each dev venv and provides the ``atcaption-train`` CLI (``cli.py``).
Modules here import the shared ``atcaption`` package for anything both sides
need (transcript normalization, airport index, metadata parsing, the
transcriber framework) — the dependency runs one way only, training ->
shared. ``training/scripts/*.py`` add the repo root to ``sys.path``
themselves so they also run without the editable install.
"""
