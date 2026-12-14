"""Charger limit number: sends easee.set_charger_dynamic_limit (Q1, Q2)."""

from __future__ import annotations

from typing import Any

from homeassistant.components.number import NumberDeviceClass, NumberEntity, NumberMode
from homeassistant.const import UnitOfElectricCurrent
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .entity import ProbeEntity
from .probe import Probe, ProbeConfigEntry


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ProbeConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Add the number when a charger was picked."""
    if entry.runtime_data.charger_device_id:
        async_add_entities([ChargerLimitNumber(entry.runtime_data)])


class ChargerLimitNumber(ProbeEntity, NumberEntity):
    """6-32 A. Each change is one easee.set_charger_dynamic_limit call."""

    _attr_device_class = NumberDeviceClass.CURRENT
    _attr_native_unit_of_measurement = UnitOfElectricCurrent.AMPERE
    _attr_native_min_value = 6
    _attr_native_max_value = 32
    _attr_native_step = 1
    _attr_mode = NumberMode.BOX

    def __init__(self, probe: Probe) -> None:
        """Create."""
        super().__init__(probe, "charger_limit", "Charger dynamic limit")

    @property
    def native_value(self) -> float | None:
        """Last value sent, else what the charger reports."""
        if self.probe.last_set is not None:
            return self.probe.last_set
        return self.probe.reported_limit()

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Read-back and targeting."""
        return {
            "reported_limit": self.probe.reported_limit(),
            "target_style": self.probe.target_style,
            "time_to_live": self.probe.ttl or None,
            "initial_limit": self.probe.saved.get("initial_limit"),
        }

    async def async_set_native_value(self, value: float) -> None:
        """Send the limit."""
        await self.probe.async_set_limit(value)
