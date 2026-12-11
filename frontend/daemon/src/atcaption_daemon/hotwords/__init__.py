"""Hotword stack management (REQUIREMENTS §8, tasks P1.5/P1.6).

``overlay`` generates the location-aware airport layer (nearest-airport
spoken names from the shared index); ``stack`` layers it with the static
phraseology files and the ownship callsign into the immutable
:class:`~atcaption_daemon.hotwords.stack.HotwordStack` snapshot the pipeline
sends with each ``/inference`` request.
"""

from atcaption_daemon.hotwords.overlay import (
    KM_PER_NM,
    DEFAULT_TYPES,
    AirportOverlay,
    find_airports_module,
    find_by_ident,
    generate_overlay,
    load_airport_records,
)
from atcaption_daemon.hotwords.stack import (
    DEFAULT_BOOST,
    DEFAULT_RADIUS_NM,
    HotwordStack,
    HotwordStackManager,
    Location,
)

__all__ = [
    "KM_PER_NM",
    "DEFAULT_BOOST",
    "DEFAULT_RADIUS_NM",
    "DEFAULT_TYPES",
    "AirportOverlay",
    "HotwordStack",
    "HotwordStackManager",
    "Location",
    "find_airports_module",
    "find_by_ident",
    "generate_overlay",
    "load_airport_records",
]
