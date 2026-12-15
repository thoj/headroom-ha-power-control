"""Charger types (G1): what Headroom sends to a charger and how it reads one.

Each type is two modules. ``<type>_actions.py`` has no Home Assistant imports: it says what
the type can do (its ``ChargerTraits``, which the core plans with) and turns the core's
commands into action calls. The simulator uses it too, so both send the same calls.
``<type>.py`` reads the charger's entities and holds its setup fields; ``registry.py`` lists
those. A new type is these two modules and a line here and in ``registry.py``.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from ..const import CHARGER_EASEE, CHARGER_GENERIC, CHARGER_TYPES, CONF_CHARGER_TYPE
from ..core.model import ChargerTraits
from .calls import FORBIDDEN_CALLS, ChargerActions, ServiceCall
from .easee_actions import EASEE_TRAITS
from .generic_actions import generic_traits

__all__ = [
    "FORBIDDEN_CALLS",
    "ChargerActions",
    "ServiceCall",
    "charger_type",
    "traits_for",
]


def charger_type(data: Mapping[str, Any]) -> str:
    """The type of one charger subentry; one saved before types existed is Easee."""
    kind = str(data.get(CONF_CHARGER_TYPE) or CHARGER_EASEE)
    if kind not in CHARGER_TYPES:
        raise ValueError(f"unknown charger type {kind}")
    return kind


def traits_for(data: Mapping[str, Any]) -> ChargerTraits:
    """What the charger can do, from its subentry."""
    if charger_type(data) == CHARGER_GENERIC:
        return generic_traits(data)
    return EASEE_TRAITS
