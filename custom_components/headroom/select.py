"""Budget mode as an entity (B2, E4)."""

from __future__ import annotations

from collections.abc import Iterable
from typing import TYPE_CHECKING

from homeassistant.components.select import SelectEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .const import BUDGET_DYNAMIC, BUDGET_STATIC, CONF_BUDGET_MODE
from .entity import HOME, HeadroomEntity, add_per_item

if TYPE_CHECKING:
    from .runtime import HeadroomRuntime


class BudgetModeSelect(HeadroomEntity, SelectEntity):
    """Static or dynamic budget."""

    def __init__(self, runtime: HeadroomRuntime) -> None:
        super().__init__(runtime, HOME, CONF_BUDGET_MODE)
        self._attr_options = [BUDGET_STATIC, BUDGET_DYNAMIC]

    @property
    def current_option(self) -> str:
        return str(self.runtime.value(CONF_BUDGET_MODE) or BUDGET_STATIC)

    async def async_select_option(self, option: str) -> None:
        await self.runtime.async_set_value(CONF_BUDGET_MODE, option)


def _make(runtime: HeadroomRuntime, item_id: str, kind: str) -> Iterable[SelectEntity]:
    if item_id == HOME:
        yield BudgetModeSelect(runtime)


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback
) -> None:
    """Set up the select."""
    add_per_item(hass, entry, async_add_entities, _make)
