"""Deterministic transcript normalization utilities (facade over ``atcaption.postprocess``)."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import ModuleType


def _load_postprocess() -> ModuleType:
    try:
        from atcaption import postprocess as pp

        return pp
    except ImportError:  # pragma: no cover — isolated B10 file-load fallback
        existing = sys.modules.get("atcaption_shared_postprocess")
        if existing is not None:
            return existing
        pp_dir = Path(__file__).resolve().parent / "postprocess"
        init_path = pp_dir / "__init__.py"
        spec = importlib.util.spec_from_file_location(
            "atcaption_shared_postprocess",
            init_path,
            submodule_search_locations=[str(pp_dir)],
        )
        if spec is None or spec.loader is None:
            raise ImportError(f"cannot load postprocess package from {init_path}")
        mod = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = mod
        spec.loader.exec_module(mod)
        return mod


_pp = _load_postprocess()

_CLEAN_PIPELINE = _pp.default_pipeline(stages=(_pp.Stage.CLEAN,))
_ATC_PIPELINE = _pp.default_pipeline(
    stages=(_pp.Stage.LEXICAL, _pp.Stage.NUMBERS, _pp.Stage.DOMAIN)
)
_EVAL_PIPELINE = _pp.default_pipeline(
    stages=(_pp.Stage.CLEAN, _pp.Stage.LEXICAL, _pp.Stage.NUMBERS, _pp.Stage.DOMAIN)
)
_EVAL_CTX = _pp.PostProcessContext(mode="eval")


def normalize_transcript(text: str) -> str:
    """Strip model special/timestamp tokens (<|...|>) and bracketed non-speech tags ([...]), then normalize spaces."""
    return _CLEAN_PIPELINE.run(text, _EVAL_CTX)


def normalize_atc(text: str) -> str:
    """ATC-domain post-normalization for eval scoring (harmonization, idempotent)."""
    return _ATC_PIPELINE.run(text, _EVAL_CTX)


def post_normalize_transcript(
    text: str,
    *,
    context: _pp.PostProcessContext | None = None,
    mode: str | None = None,
) -> str:
    """Production / eval post-processor delegating to ``atcaption.postprocess``.

    Defaults to ``mode="eval"`` for backward compatibility with existing eval
    scorers and batch callers. Pass ``mode="display"`` (or a ``PostProcessContext``
    with ``mode="display"``) for cockpit UI formatting and location-aware repair.
    """
    if context is None and (mode is None or mode == "eval"):
        return _EVAL_PIPELINE.run(text, _EVAL_CTX)
    return _pp.run_postprocess(text, context=context, mode=mode)
