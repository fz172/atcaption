"""Extensible, pure-stdlib ATC transcript post-processing pipeline."""

from __future__ import annotations

from typing import Iterable, Sequence

from .base import (
    BasePostProcessor,
    PluginRegistry,
    PostProcessContext,
    PostProcessPipeline,
    PostProcessor,
    Stage,
)
from .plugins import load_builtin_plugins
from .plugins.adsb_callsign import extract_high_confidence_n_tails
from .plugins.callsign_taxiway_compact import expand_compact_display
from .reranker import (
    Candidate,
    CandidateScore,
    RerankResult,
    rerank_candidates,
    score_atc_domain,
)

__all__ = [
    "Stage",
    "PostProcessContext",
    "PostProcessor",
    "BasePostProcessor",
    "PluginRegistry",
    "PostProcessPipeline",
    "DEFAULT_REGISTRY",
    "register_plugin",
    "unregister_plugin",
    "get_plugin",
    "list_plugins",
    "default_pipeline",
    "run_postprocess",
    "extract_high_confidence_n_tails",
    "expand_compact_display",
    "Candidate",
    "CandidateScore",
    "RerankResult",
    "score_atc_domain",
    "rerank_candidates",
]

DEFAULT_REGISTRY = PluginRegistry()
load_builtin_plugins(DEFAULT_REGISTRY)


def register_plugin(plugin: PostProcessor, *, replace: bool = False) -> None:
    """Register a plugin on the default global registry."""
    DEFAULT_REGISTRY.register(plugin, replace=replace)


def unregister_plugin(name: str) -> PostProcessor | None:
    """Remove a plugin from the default global registry."""
    return DEFAULT_REGISTRY.unregister(name)


def get_plugin(name: str) -> PostProcessor | None:
    """Fetch a registered plugin by name from the default global registry."""
    return DEFAULT_REGISTRY.get(name)


def list_plugins() -> tuple[str, ...]:
    """Ordered plugin names in the default global registry."""
    return DEFAULT_REGISTRY.names()


def default_pipeline(
    *,
    enabled: Iterable[str] | None = None,
    disabled: Iterable[str] | None = None,
    extra_plugins: Sequence[PostProcessor] = (),
    stages: Iterable[Stage] | None = None,
) -> PostProcessPipeline:
    """Construct a pipeline from ``DEFAULT_REGISTRY``."""
    return PostProcessPipeline.from_registry(
        DEFAULT_REGISTRY,
        enabled=enabled,
        disabled=disabled,
        extra_plugins=extra_plugins,
        stages=stages,
    )


def run_postprocess(
    text: str,
    *,
    context: PostProcessContext | None = None,
    mode: str | None = None,
    pipeline: PostProcessPipeline | None = None,
) -> str:
    """Convenience entry point to run the post-processing pipeline on ``text``."""
    if context is None:
        effective_ctx = PostProcessContext(mode=mode or "eval")
    elif mode is not None and context.mode != mode:
        effective_ctx = PostProcessContext(
            mode=mode,
            active_airport=context.active_airport,
            nearby_airports=context.nearby_airports,
            active_runways=context.active_runways,
            active_frequencies=context.active_frequencies,
            active_taxiways=context.active_taxiways,
            callsign=context.callsign,
            nearby_callsigns=context.nearby_callsigns,
            duration_sec=context.duration_sec,
        )
    else:
        effective_ctx = context
    pipe = pipeline if pipeline is not None else default_pipeline()
    return pipe.run(text, effective_ctx)
