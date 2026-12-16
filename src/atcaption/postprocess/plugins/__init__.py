"""Auto-discovery loader for built-in post-processing plugins.

Any module in this package (whose name does not start with ``_``) exporting a
``PLUGINS`` sequence of :class:`~atcaption.postprocess.base.PostProcessor`
instances is automatically registered.
"""

from __future__ import annotations

import importlib
import pkgutil
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from ..base import PluginRegistry

__all__ = ["load_builtin_plugins"]


def load_builtin_plugins(registry: PluginRegistry, *, replace: bool = False) -> None:
    """Import all non-private modules in ``plugins/`` and register their ``PLUGINS``."""
    pkg_name = __package__
    if not pkg_name:  # pragma: no cover
        return
    for mod_info in sorted(pkgutil.iter_modules(__path__), key=lambda m: m.name):
        if mod_info.name.startswith("_"):
            continue
        mod = importlib.import_module(f"{pkg_name}.{mod_info.name}")
        plugins = getattr(mod, "PLUGINS", ())
        for plugin in plugins:
            registry.register(plugin, replace=replace)
