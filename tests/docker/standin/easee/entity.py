"""Entities with the keys and unique ids easee_hass gives (``<serial>_<key>``)."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity import Entity

from . import DOMAIN, StandIn


class StandInEntity(Entity):
    _attr_has_entity_name = True
    _attr_should_poll = False

    def __init__(self, item: StandIn, key: str, value: Callable[[StandIn], Any]) -> None:
        self.item = item
        self.value = value
        self._attr_translation_key = key
        self._attr_name = key.replace("_", " ").capitalize()
        self._attr_unique_id = f"{item.serial}_{key}"
        self._attr_device_info = DeviceInfo(identifiers={(DOMAIN, item.serial)})
        self._last: Any = None

    async def async_added_to_hass(self) -> None:
        self.item.listeners.append(self._changed)
        self.async_on_remove(lambda: self.item.listeners.remove(self._changed))

    def _changed(self) -> None:
        now = (self.value(self.item), self.extra_state_attributes)
        if now != self._last:
            self._last = now
            self.async_write_ha_state()
