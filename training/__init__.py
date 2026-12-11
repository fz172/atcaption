"""ATCaption training-only code: LoRA training, export, dataset packaging,
audio segmentation, draft labeling, benchmark evaluation, and the audit UI.

This package is development-time only. It is intentionally NOT part of the
installable ``atcaption`` shared package — production / Raspberry Pi
deployments ship ``src/atcaption`` (shared runtime) + ``frontend/`` and never
import this package.

Modules here import the shared ``atcaption`` package for anything both sides
need (transcript normalization, airport index, metadata parsing, the
transcriber framework). Run scripts from the repository root so the ``training``
package is importable; ``training/scripts/*.py`` add the repo root to
``sys.path`` themselves.
"""
