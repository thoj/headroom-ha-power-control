"""Whether Headroom has shed a load or turned a thermostat down (E, D6)."""

from __future__ import annotations

from collections.abc import Iterable
from typing import TYPE_CHECKING, Any

from homeassistant.components.binary_sensor import BinarySensorEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .const import SUBENTRY_LOAD, SUBENTRY_THERMOSTAT
from .entity import HeadroomEntity, add_per_item

if TYPE_CHECKING:
    from .runtime import HeadroomRuntime


class ShedSensor(HeadroomEntity, BinarySensorEntity):
    """On while the addon keeps the load off or the thermostat down."""

    def __init__(self, runtime: HeadroomRuntime, item_id: str, kind: str) -> None:
        super().__init__(runtime, item_id, "shed" if kind == SUBENTRY_LOAD else "turned_down")
        self._group = "loads" if kind == SUBENTRY_LOAD else "thermostats"

    def _view(self) -> Any:
        status = self.runtime.status
        return None if status is None else getattr(status, self._group).get(self.item_id)

    @property
    def is_on(self) -> bool | None:
        view = self._view()
        return None if view is None else view.state == "shed"

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        view = self._view()
        return None if view is None else {"state": view.state.replace(" ", "_")}


def _make(runtime: HeadroomRuntime, item_id: str, kind: str) -> Iterable[ShedSensor]:
    if kind in (SUBENTRY_LOAD, SUBENTRY_THERMOSTAT):
        yield ShedSensor(runtime, item_id, kind)


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback
) -> None:
    """Set up the binary sensors."""
    add_per_item(hass, entry, async_add_entities, _make)
