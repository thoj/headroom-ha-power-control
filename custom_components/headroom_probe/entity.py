"""Base entity for the Headroom probe."""

from __future__ import annotations

from homeassistant.helpers.device_registry import DeviceEntryType, DeviceInfo
from homeassistant.helpers.entity import Entity

from .const import DOMAIN
from .probe import Probe


class ProbeEntity(Entity):
    """Entity on the probe device, written by the probe's step."""

    _attr_has_entity_name = True
    _attr_should_poll = False
    _slow = False  # True: update every DIAG_EVERY_S instead of every step

    def __init__(self, probe: Probe, key: str, name: str) -> None:
        """Name the entity and attach it to the probe device."""
        self.probe = probe
        self._attr_name = name
        self._attr_unique_id = f"{probe.entry.entry_id}_{key}"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, probe.entry.entry_id)},
            name="Headroom probe",
            entry_type=DeviceEntryType.SERVICE,
        )

    async def async_added_to_hass(self) -> None:
        """Follow the probe's step."""
        listeners = self.probe.slow_listeners if self._slow else self.probe.fast_listeners
        listeners.append(self.async_write_ha_state)
        self.async_on_remove(lambda: listeners.remove(self.async_write_ha_state))
