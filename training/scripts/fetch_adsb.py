#!/usr/bin/env python3
"""Standalone entry point for pulling and filtering historical ADS-B traces.

Equivalent to ``atcaption-train fetch-adsb``. Ensures the repository root is on
``sys.path`` so this script also runs directly without an editable install.
"""

from __future__ import annotations

import sys
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[2]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))
_SRC_DIR = _REPO_ROOT / "src"
if _SRC_DIR.is_dir() and str(_SRC_DIR) not in sys.path:
    sys.path.insert(0, str(_SRC_DIR))

from training.adsb import main  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(main())
