"""Plugin-based transcript post-processing core (pure Python stdlib).

Defines the stage ordering, execution context, plugin protocol/base class,
thread-safe registry (with optional ``importlib.metadata`` entry-point
discovery), and deterministic pipeline runner.
"""

from __future__ import annotations

import importlib.metadata
import re
import threading
from dataclasses import dataclass
from enum import IntEnum
from typing import Iterable, Protocol, Sequence, runtime_checkable

__all__ = [
    "Stage",
    "PostProcessContext",
    "PostProcessor",
    "BasePostProcessor",
    "PluginRegistry",
    "PostProcessPipeline",
]

_WS_RE = re.compile(r"\s+")


class Stage(IntEnum):
    """Execution order buckets for post-processing plugins."""

    CLEAN = 10
    LEXICAL = 20
    NUMBERS = 30
    DOMAIN = 40
    CONTEXT = 50
    DISPLAY = 60


@dataclass(frozen=True, slots=True)
class PostProcessContext:
    """Per-utterance context passed to every plugin.

    ``mode`` is either ``"eval"`` (lowercased ATC-harmonized scoring text) or
    ``"display"`` (cockpit UI formatting with context-aware repair + casing).
    """

    mode: str = "eval"
    active_airport: str | None = None
    nearby_airports: tuple[str, ...] = ()
    active_runways: tuple[str, ...] = ()
    active_frequencies: tuple[str, ...] = ()
    active_taxiways: tuple[str, ...] = ()
    callsign: str | None = None
    nearby_callsigns: tuple[str, ...] = ()
    duration_sec: float | None = None

    def __post_init__(self) -> None:
        if self.mode not in ("eval", "display"):
            raise ValueError(f"PostProcessContext.mode must be 'eval' or 'display', got {self.mode!r}")


@runtime_checkable
class PostProcessor(Protocol):
    """Protocol implemented by all transcript post-processing plugins."""

    name: str
    stage: Stage
    order: int
    modes: frozenset[str]

    def process(self, text: str, ctx: PostProcessContext) -> str: ...


class BasePostProcessor:
    """Convenience base class for post-processing plugins."""

    name: str = ""
    stage: Stage = Stage.LEXICAL
    order: int = 50
    modes: frozenset[str] = frozenset({"eval", "display"})

    def process(self, text: str, ctx: PostProcessContext) -> str:
        raise NotImplementedError


def _sort_key(plugin: PostProcessor) -> tuple[int, int, str]:
    return (int(plugin.stage), int(plugin.order), plugin.name)


class PluginRegistry:
    """Thread-safe registry of named :class:`PostProcessor` plugins."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._plugins: dict[str, PostProcessor] = {}

    def register(self, plugin: PostProcessor, *, replace: bool = False) -> None:
        """Register a plugin instance; reject duplicates unless ``replace=True``."""
        if not getattr(plugin, "name", ""):
            raise ValueError("PostProcessor plugin must define a non-empty 'name'")
        if not callable(getattr(plugin, "process", None)):
            raise TypeError(f"plugin {plugin.name!r} has no callable process(text, ctx)")
        with self._lock:
            if plugin.name in self._plugins and not replace:
                raise ValueError(f"duplicate post-processor plugin name: {plugin.name!r}")
            self._plugins[plugin.name] = plugin

    def unregister(self, name: str) -> PostProcessor | None:
        """Remove a plugin by name, returning it if present."""
        with self._lock:
            return self._plugins.pop(name, None)

    def get(self, name: str) -> PostProcessor | None:
        with self._lock:
            return self._plugins.get(name)

    def all(self) -> tuple[PostProcessor, ...]:
        """Return all registered plugins sorted by ``(stage, order, name)``."""
        with self._lock:
            return tuple(sorted(self._plugins.values(), key=_sort_key))

    def names(self) -> tuple[str, ...]:
        return tuple(p.name for p in self.all())

    def discover_entry_points(
        self,
        group: str = "atcaption.postprocessors",
        *,
        replace: bool = False,
    ) -> int:
        """Load plugins exposed via Python entry points (``importlib.metadata``).

        Each entry point may resolve to a :class:`PostProcessor` instance, a
        no-arg callable/class returning one, or a sequence of them.
        """
        loaded = 0
        try:
            eps = importlib.metadata.entry_points(group=group)
        except Exception:  # noqa: BLE001 — broken env metadata must not crash daemon
            return 0
        for ep in eps:
            try:
                obj = ep.load()
                items = obj if isinstance(obj, (list, tuple)) else (obj,)
                for item in items:
                    plugin = item() if isinstance(item, type) or (
                        callable(item) and not isinstance(item, PostProcessor)
                    ) else item
                    self.register(plugin, replace=replace)
                    loaded += 1
            except Exception:  # noqa: BLE001 — isolate bad third-party plugin
                continue
        return loaded


class PostProcessPipeline:
    """Ordered pipeline of :class:`PostProcessor` plugins."""

    def __init__(self, plugins: Sequence[PostProcessor]) -> None:
        self._plugins: tuple[PostProcessor, ...] = tuple(sorted(plugins, key=_sort_key))

    @property
    def plugins(self) -> tuple[PostProcessor, ...]:
        return self._plugins

    @classmethod
    def from_registry(
        cls,
        registry: PluginRegistry | None = None,
        *,
        enabled: Iterable[str] | None = None,
        disabled: Iterable[str] | None = None,
        extra_plugins: Sequence[PostProcessor] = (),
        stages: Iterable[Stage] | None = None,
    ) -> PostProcessPipeline:
        """Build a pipeline from a registry with optional include/exclude filters."""
        if registry is None:
            from . import DEFAULT_REGISTRY

            registry = DEFAULT_REGISTRY
        enabled_set = set(enabled) if enabled is not None else None
        disabled_set = set(disabled) if disabled is not None else set()
        stage_set = {int(s) for s in stages} if stages is not None else None

        selected: list[PostProcessor] = []
        for p in registry.all():
            if enabled_set is not None and p.name not in enabled_set:
                continue
            if p.name in disabled_set:
                continue
            if stage_set is not None and int(p.stage) not in stage_set:
                continue
            selected.append(p)
        for extra in extra_plugins:
            if stage_set is not None and int(extra.stage) not in stage_set:
                continue
            selected.append(extra)
        return cls(selected)

    def run(self, text: str, ctx: PostProcessContext | None = None) -> str:
        """Run all matching plugins in order and return the final text."""
        out, _ = self.run_with_trace(text, ctx)
        return out

    def run_with_trace(
        self,
        text: str,
        ctx: PostProcessContext | None = None,
    ) -> tuple[str, list[tuple[str, str, str]]]:
        """Run pipeline and return ``(result, [(plugin_name, before, after), ...])``."""
        if not text:
            return ("", [])
        effective_ctx = ctx or PostProcessContext()
        cur = text
        trace: list[tuple[str, str, str]] = []
        for plugin in self._plugins:
            if effective_ctx.mode not in plugin.modes:
                continue
            nxt = plugin.process(cur, effective_ctx)
            if nxt != cur:
                trace.append((plugin.name, cur, nxt))
                cur = nxt
        cleaned = _WS_RE.sub(" ", cur).strip()
        return (cleaned, trace)
