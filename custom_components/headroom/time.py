"""Each car's ready-by time as an entity (S6, E4)."""

from __future__ import annotations

from collections.abc import Iterable
from datetime import time
from typing import TYPE_CHECKING

from homeassistant.components.time import TimeEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .config import parse_time
from .const import CONF_READY_BY, SUBENTRY_CAR
from .core.const import DEFAULT_READY_BY
from .entity import HeadroomEntity, add_per_item

if TYPE_CHECKING:
    from .runtime import HeadroomRuntime


class ReadyByTime(HeadroomEntity, TimeEntity):
    """When the car should reach its target."""

    def __init__(self, runtime: HeadroomRuntime, item_id: str) -> None:
        super().__init__(runtime, item_id, CONF_READY_BY)

    @property
    def native_value(self) -> time:
        return parse_time(self.runtime.value(CONF_READY_BY, self.item_id)) or DEFAULT_READY_BY

    async def async_set_value(self, value: time) -> None:
        await self.runtime.async_set_value(CONF_READY_BY, value.isoformat(), self.item_id)


def _make(runtime: HeadroomRuntime, item_id: str, kind: str) -> Iterable[TimeEntity]:
    if kind == SUBENTRY_CAR:
        yield ReadyByTime(runtime, item_id)


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback
) -> None:
    """Set up the time entities."""
    add_per_item(hass, entry, async_add_entities, _make)
