"""Sensors: projected hour use, integrated hour energy, one diagnostic per question, items."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from homeassistant.components.sensor import SensorDeviceClass, SensorEntity, SensorStateClass
from homeassistant.config_entries import ConfigSubentry
from homeassistant.const import EntityCategory, UnitOfEnergy
from homeassistant.core import HomeAssistant
from homeassistant.helpers.device_registry import DeviceEntryType, DeviceInfo
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .const import DOMAIN
from .entity import ProbeEntity
from .probe import QUESTIONS, Probe, ProbeConfigEntry


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ProbeConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Add the probe sensors, and one item sensor per subentry."""
    probe = entry.runtime_data
    async_add_entities(
        [
            ProjectedHourSensor(probe),
            HourEnergySensor(probe),
            *(QuestionSensor(probe, key) for key in QUESTIONS),
        ]
    )

    def add_item(subentry: ConfigSubentry) -> None:
        async_add_entities([ItemSensor(subentry)], config_subentry_id=subentry.subentry_id)

    for subentry in entry.subentries.values():
        add_item(subentry)
    probe.subentry_adders.append(add_item)


class ProjectedHourSensor(ProbeEntity, SensorEntity):
    """Energy so far this hour plus current power times the time left."""

    _attr_device_class = SensorDeviceClass.ENERGY
    _attr_native_unit_of_measurement = UnitOfEnergy.KILO_WATT_HOUR
    _attr_suggested_display_precision = 2

    def __init__(self, probe: Probe) -> None:
        """Create."""
        super().__init__(probe, "projected_hour_use", "Projected hour use")

    @property
    def native_value(self) -> float | None:
        """Projection in kWh."""
        p = self.probe.projected_kwh
        return round(p, 4) if p is not None else None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Inputs of the projection, and what a control step would have sent."""
        energy, source = self.probe.hour_energy()
        return {
            "energy_so_far_kwh": round(energy, 4),
            "source": source,
            "power_w": self.probe.power_w,
            "budget_kwh": self.probe.budget,
            "would_set_a": self.probe.would_set_a,
        }


class HourEnergySensor(ProbeEntity, SensorEntity):
    """Import this clock hour, integrated from power (M3)."""

    _attr_device_class = SensorDeviceClass.ENERGY
    _attr_state_class = SensorStateClass.TOTAL
    _attr_native_unit_of_measurement = UnitOfEnergy.KILO_WATT_HOUR
    _attr_suggested_display_precision = 3

    def __init__(self, probe: Probe) -> None:
        """Create."""
        super().__init__(probe, "integrated_hour_energy", "Integrated hour energy")

    @property
    def native_value(self) -> float:
        """Integrated kWh this hour."""
        return round(self.probe.integrated_kwh, 4)

    @property
    def last_reset(self) -> datetime:
        """Start of the clock hour."""
        return self.probe.hour_start


class QuestionSensor(ProbeEntity, SensorEntity):
    """Short answer to one question as state, details as (unrecorded) attributes."""

    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _unrecorded_attributes = frozenset({"question", "details"})
    _slow = True

    def __init__(self, probe: Probe, key: str) -> None:
        """Create."""
        super().__init__(probe, key, f"{key.upper() if key[0] == 'q' else key.title()} answer")
        self._key = key

    @property
    def native_value(self) -> str:
        """Short answer, at most 255 characters."""
        return self.probe.summaries()[self._key]["answer"]

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Question and details."""
        item = self.probe.summaries()[self._key]
        return {"question": item["question"], "details": item["details"]}


class ItemSensor(SensorEntity):
    """One per subentry: shows that it appeared without a restart (Q5)."""

    _attr_has_entity_name = True
    _attr_should_poll = False
    _attr_name = None

    def __init__(self, subentry: ConfigSubentry) -> None:
        """Create from the subentry."""
        self._attr_unique_id = subentry.subentry_id
        self._attr_native_value = subentry.subentry_type
        self._attr_extra_state_attributes = dict(subentry.data)
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, subentry.subentry_id)},
            name=f"Probe {subentry.subentry_type} {subentry.title}",
            entry_type=DeviceEntryType.SERVICE,
        )
