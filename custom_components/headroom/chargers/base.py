"""What each charger type gives the Home Assistant layer (G1).

A ``ChargerDriver`` is one type: its setup fields and checks, and ``bind``, which makes a
``BoundCharger`` for one charger subentry while the entry is loaded. The bound charger reads
the charger's entities into the core's ``ChargerReading`` and holds its ``ChargerActions``.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Mapping
from typing import Any

import probatio as vol
from homeassistant.core import HomeAssistant

from ..const import PHASE_MODES
from ..core import ChargerReading
from .calls import ChargerActions


class BoundCharger(ABC):
    """One charger while the entry is loaded."""

    actions: ChargerActions

    @abstractmethod
    def read(self, hass: HomeAssistant) -> ChargerReading:
        """K7: unusable entities read as unavailable; reading never raises."""

    def circuit(self, hass: HomeAssistant) -> tuple[str, float] | None:
        """The charger's circuit id and rating, for a type with circuit limits (C18)."""
        return None

    @abstractmethod
    def diagnostics(self) -> dict[str, Any]:
        """The entities in use, for the diagnostics download."""


class ChargerDriver(ABC):
    """One charger type."""

    key: str
    identity: str  # The setup field that names the charger: two chargers never share it.
    kept: tuple[str, ...] = ()  # Kept on reconfigure while the identity stays the same.
    phase_modes: tuple[str, ...] = PHASE_MODES

    @abstractmethod
    def bind(self, hass: HomeAssistant, data: Mapping[str, Any]) -> BoundCharger:
        """The charger of one subentry."""

    @abstractmethod
    def fields(self, hass: HomeAssistant) -> dict[Any, Any]:
        """The type's own fields in the charger form, after the name."""

    def check(self, hass: HomeAssistant, data: Mapping[str, Any]) -> dict[str, str]:
        """Errors by field for the charger form."""
        return {}

    def finish(self, hass: HomeAssistant, data: dict[str, Any]) -> dict[str, Any]:
        """The subentry data to save, with anything the type works out itself."""
        return data

    def entities_schema(self, hass: HomeAssistant, data: Mapping[str, Any]) -> vol.Schema | None:
        """A second form for entities found from the charger, or None for no second form."""
        return None

    def entities_suggested(self, hass: HomeAssistant, data: Mapping[str, Any]) -> dict[str, Any]:
        return {}

    def check_entities(self, hass: HomeAssistant, data: Mapping[str, Any]) -> dict[str, str]:
        return {}
