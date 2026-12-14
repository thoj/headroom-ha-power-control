"""The master switch (K8) and each charger's charge now and excluded (C18, E4, D9)."""

from __future__ import annotations

from collections.abc import Iterable
from typing import TYPE_CHECKING, Any

from homeassistant.components.switch import SwitchEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .const import SUBENTRY_CHARGER
from .entity import HOME, HeadroomEntity, add_per_item

if TYPE_CHECKING:
    from .runtime import HeadroomRuntime


class MasterSwitch(HeadroomEntity, SwitchEntity):
    """K8: off lets go of every charger, load and thermostat."""

    def __init__(self, runtime: HeadroomRuntime) -> None:
        super().__init__(runtime, HOME, "master")

    @property
    def is_on(self) -> bool:
        return self.runtime.state.enabled

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self.runtime.async_set_enabled(True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self.runtime.async_set_enabled(False)


class ChargerSwitch(HeadroomEntity, SwitchEntity):
    """C18: charge now, or excluded."""

    def __init__(self, runtime: HeadroomRuntime, item_id: str, key: str) -> None:
        super().__init__(runtime, item_id, key)
        self._key = key

    @property
    def is_on(self) -> bool:
        cs = self.runtime.state.chargers.get(self.item_id)
        return cs is not None and bool(getattr(cs, self._key))

    async def _set(self, on: bool) -> None:
        if self._key == "charge_now":
            await self.runtime.async_set_charge_now(self.item_id, on)
        else:
            await self.runtime.async_set_excluded(self.item_id, on)

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self._set(True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self._set(False)


def _make(runtime: HeadroomRuntime, item_id: str, kind: str) -> Iterable[SwitchEntity]:
    if item_id == HOME:
        yield MasterSwitch(runtime)
    elif kind == SUBENTRY_CHARGER:
        yield ChargerSwitch(runtime, item_id, "charge_now")
        yield ChargerSwitch(runtime, item_id, "excluded")


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback
) -> None:
    """Set up the switches."""
    add_per_item(hass, entry, async_add_entities, _make)
