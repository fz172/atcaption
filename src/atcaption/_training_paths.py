"""sys.path bootstrap for reaching the dev-only ``training`` package.

``training/`` lives at the repository root and is intentionally not part of the
installable ``atcaption`` shared package (production installs never ship it).
The shared CLI and the transcriber factory lazily add the repo root to
``sys.path`` so training subcommands and teacher backends stay reachable in a
dev checkout — without creating an import-time dependency on it.

Production code paths (e.g. the CrispASR backend) never call this.
"""

from __future__ import annotations

import sys
from pathlib import Path


def repo_root() -> Path:
    """Return the repository root (the directory holding ``pyproject.toml``)."""
    here = Path(__file__).resolve()
    for parent in here.parents:
        if (parent / "pyproject.toml").exists():
            return parent
    raise RuntimeError("Could not locate repository root (no pyproject.toml found upward from src/atcaption)")


def ensure_training_on_path() -> Path:
    """Add the repo root to ``sys.path`` so ``import training.*`` resolves.

    Idempotent. Returns the repo root that was ensured.
    """
    root = repo_root()
    if str(root) not in sys.path:
        sys.path.insert(0, str(root))
    return root
