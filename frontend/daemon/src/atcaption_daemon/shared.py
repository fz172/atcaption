"""Reuse of the pure-stdlib modules from the shared ``atcaption`` package.

The daemon reuses pieces of ``src/atcaption`` (§7 "Why this split"):

* ``atcaption.normalize.post_normalize_transcript`` — ATC digit post-normalizer
* ``atcaption.transcribers.degeneration.guard_transcript`` /
  ``truncate_repetition`` — repetition-loop truncation
* ``atcaption.airports`` — airport index load / nearest-airport search
* ``atcaption.wer`` — frozen WER scoring path (P2.3 regression suite)

These modules are pure stdlib, but the ``atcaption`` *distribution* carries
heavy ML dependencies (torch, transformers, ...) that must never be installed
in the Pi daemon venv (§12.4). Dependency strategy, tracked as **B10** in
REQUIREMENTS §14:

1. Try a normal ``import atcaption.*`` — in the dev checkout ``uv sync``
   installs ``atcaption`` editable, and its core modules import without
   pulling torch (backend imports are lazy by design).
2. Fallback: file-based load from an explicit source directory
   (``--atcaption-src`` CLI flag / ``ATCAPTION_SRC`` env). Production
   ``install.sh`` places the lightweight subset at a known path and points
   this at it; the Pi venv never installs the root distribution.

Usage::

    from atcaption_daemon.shared import post_normalize, guard, airports
    text = post_normalize(raw_text)
"""

from __future__ import annotations

import importlib.util
import os
import sys
from functools import lru_cache
from pathlib import Path
from types import ModuleType
from typing import Any

# Modules the daemon is allowed to load, mapped to their file path relative
# to the shared package's ``src/`` directory. Deliberately narrow: adding a
# module here is a conscious decision, not a side effect of an import.
_SHARED_MODULES: dict[str, str] = {
    "normalize": "atcaption/normalize.py",
    "postprocess": "atcaption/postprocess/__init__.py",
    "degeneration": "atcaption/transcribers/degeneration.py",
    "airports": "atcaption/airports.py",
    "wer": "atcaption/wer.py",
}


class SharedModuleError(RuntimeError):
    """Raised when a shared module cannot be located or loaded."""


def _default_src_dir() -> Path | None:
    """Best-effort default location of the repo's ``src/`` directory.

    Only used for the file-based fallback; layout is
    ``<repo>/frontend/daemon/src/atcaption_daemon/`` → ``<repo>/src``.
    """
    here = Path(__file__).resolve()
    for parent in here.parents:
        candidate = parent / "src" / "atcaption"
        if candidate.is_dir():
            return parent / "src"
    return None


@lru_cache(maxsize=None)
def _load_module(short_name: str, src_dir: str | None) -> ModuleType:
    rel = _SHARED_MODULES[short_name]

    # Strategy 1: normal import (dev checkout, or prod install of a light subset).
    try:
        import importlib

        full = rel[: -len(".py")].replace("/", ".")
        if full.endswith(".__init__"):
            full = full[: -len(".__init__")]
        return importlib.import_module(full)
    except ImportError:
        pass

    # Strategy 2: file-based load from an explicit source dir.
    if src_dir is None:
        raise SharedModuleError(
            f"cannot locate shared module '{short_name}': 'import atcaption.*' "
            "failed and no --atcaption-src / ATCAPTION_SRC was given"
        )
    path = Path(src_dir) / rel
    if not path.is_file():
        raise SharedModuleError(f"shared module file not found: {path}")
    mod_name = f"atcaption_shared_{short_name}"
    existing = sys.modules.get(mod_name)
    if existing is not None:
        return existing
    search_locs = [str(path.parent)] if rel.endswith("/__init__.py") else None
    spec = importlib.util.spec_from_file_location(
        mod_name,
        path,
        submodule_search_locations=search_locs,
    )
    if spec is None or spec.loader is None:
        raise SharedModuleError(f"cannot build import spec for {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def load(short_name: str, src_dir: str | None = None) -> ModuleType:
    """Load one shared module by short name (``normalize``/``degeneration``/``airports``).

    ``src_dir`` defaults to ``$ATCAPTION_SRC`` when set.
    """
    if src_dir is None:
        src_dir = os.environ.get("ATCAPTION_SRC") or _default_src_dir()
    return _load_module(short_name, str(src_dir) if src_dir else None)


# -- convenience accessors used by the pipeline -----------------------------


def post_normalize(text: str, src_dir: str | None = None) -> str:
    """``post_normalize_transcript`` from the shared package (eval mode)."""
    return load("normalize", src_dir).post_normalize_transcript(text)


def postprocess_module(src_dir: str | None = None) -> ModuleType:
    """The shared ``atcaption.postprocess`` plugin package."""
    return load("postprocess", src_dir)


def postprocess_text(
    text: str,
    *,
    context: Any | None = None,
    mode: str = "display",
    pipeline: Any | None = None,
    src_dir: str | None = None,
) -> str:
    """Run the shared plugin post-processing pipeline on ``text``."""
    return load("postprocess", src_dir).run_postprocess(
        text,
        context=context,
        mode=mode,
        pipeline=pipeline,
    )


def guard_transcript(
    text: str, src_dir: str | None = None, *, duration_sec: float | None = None
):  # noqa: ANN202
    """``guard_transcript`` from the shared package (degeneration guard).

    ``duration_sec`` enables the duration-scaled length cap (same argument
    the batch backend passes from the WAV length). Returns
    ``(cleaned_text, truncated)``.
    """
    return load("degeneration", src_dir).guard_transcript(text, duration_sec=duration_sec)


def airports_module(src_dir: str | None = None) -> ModuleType:
    """The shared ``atcaption.airports`` module (index + nearest-airport search)."""
    return load("airports", src_dir)


def score_wer(reference: str, hypothesis: str, src_dir: str | None = None) -> float:
    """Frozen WER score (0.0 = exact match) from the shared ``atcaption.wer``.

    P2.3 regression suite: the same scoring path the training-side benchmark
    evaluator uses (Levenshtein over ATC-normalized tokens; corpus WER is
    Σ word errors / Σ reference words — see :mod:`atcaption.wer`).
    """
    return load("wer", src_dir).score_wer(reference, hypothesis)


def wer_module(src_dir: str | None = None) -> ModuleType:
    """The shared ``atcaption.wer`` module (tokenizers + scorers)."""
    return load("wer", src_dir)
