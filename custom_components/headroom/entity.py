"""Shared base for Headroom's entities: one device for the home, one per item.

Entities do not poll: they update after every control step. Their names come from the
translations (has_entity_name), so English and Norwegian both work (N7).
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from typing import TYPE_CHECKING, Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.device_registry import DeviceEntryType, DeviceInfo
from homeassistant.helpers.entity import Entity
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .const import DOMAIN

if TYPE_CHECKING:
    from .runtime import HeadroomRuntime

HOME = ""  # The item id of the home's own entities.


class HeadroomEntity(Entity):
    """An entity of the home (item_id "") or of one charger, car, load or thermostat."""

    _attr_has_entity_name = True
    _attr_should_poll = False

    def __init__(self, runtime: HeadroomRuntime, item_id: str, key: str) -> None:
        self.runtime = runtime
        self.item_id = item_id
        entry_id = runtime.entry.entry_id
        self._attr_translation_key = key
        self._attr_unique_id = f"{entry_id}_{item_id or 'home'}_{key}"
        if item_id == HOME:
            self._attr_device_info = DeviceInfo(
                identifiers={(DOMAIN, entry_id)},
                name="Headroom",
                manufacturer="Headroom",
                entry_type=DeviceEntryType.SERVICE,
            )
        else:
            item = next(i for i in runtime.items if i.id == item_id)
            self._attr_device_info = DeviceInfo(
                identifiers={(DOMAIN, item_id)},
                name=item.title,
                manufacturer="Headroom",
                model=item.type.capitalize(),
            )

    async def async_added_to_hass(self) -> None:
        self.async_on_remove(self.runtime.async_add_listener(self._updated))

    @callback
    def _updated(self) -> None:
        self.async_write_ha_state()


def add_per_item(
    hass: HomeAssistant,
    entry: ConfigEntry,
    add: AddConfigEntryEntitiesCallback,
    make: Callable[[HeadroomRuntime, str, str], Iterable[Any]],
) -> None:
    """Add the home's entities, then each item's under its subentry (E2)."""
    runtime: HeadroomRuntime = entry.runtime_data
    _link_devices(hass, runtime)
    add(list(make(runtime, HOME, "home")))
    for item in runtime.items:
        add(list(make(runtime, item.id, item.type)), config_subentry_id=item.id)


def _link_devices(hass: HomeAssistant, runtime: HeadroomRuntime) -> None:
    """Each item's device hangs under the home's device.

    Linked in the registry, since DeviceInfo's via_device is deprecated from Home Assistant
    2026.12 while 2026.2, the oldest supported, has no via_device_id in DeviceInfo.
    """
    registry = dr.async_get(hass)
    entry_id = runtime.entry.entry_id
    home = registry.async_get_or_create(
        config_entry_id=entry_id,
        identifiers={(DOMAIN, entry_id)},
        name="Headroom",
        manufacturer="Headroom",
        entry_type=DeviceEntryType.SERVICE,
    )
    for item in runtime.items:
        device = registry.async_get_or_create(
            config_entry_id=entry_id,
            config_subentry_id=item.id,
            identifiers={(DOMAIN, item.id)},
            name=item.title,
            manufacturer="Headroom",
            model=item.type.capitalize(),
        )
        if device.via_device_id != home.id:
            registry.async_update_device(device.id, via_device_id=home.id)
