"""Settings a user changes often, as entities (E4).

Hour budget, charger priority, target charge and assumed state of charge.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from typing import TYPE_CHECKING

from homeassistant.components.number import NumberEntity, NumberEntityDescription, NumberMode
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import PERCENTAGE, EntityCategory, UnitOfEnergy
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .const import (
    CONF_ASSUMED_SOC,
    CONF_HOUR_BUDGET,
    CONF_PRIORITY,
    CONF_TARGET,
    SUBENTRY_CAR,
    SUBENTRY_CHARGER,
)
from .core.const import DEFAULT_ASSUMED_SOC_PCT, DEFAULT_TARGET_SOC_PCT
from .entity import HOME, HeadroomEntity, add_per_item

if TYPE_CHECKING:
    from .runtime import HeadroomRuntime


@dataclass(frozen=True, kw_only=True)
class HeadroomNumberDescription(NumberEntityDescription):
    """A setting entity: the config key it changes, and its default."""

    default: float


HOUR_BUDGET = HeadroomNumberDescription(
    key=CONF_HOUR_BUDGET,
    translation_key="hour_budget",
    native_min_value=0.5,
    native_max_value=100,
    native_step=0.1,
    native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
    mode=NumberMode.BOX,
    default=0,
)
PRIORITY = HeadroomNumberDescription(
    key=CONF_PRIORITY,
    translation_key="priority",
    native_min_value=1,
    native_max_value=99,
    native_step=1,
    mode=NumberMode.BOX,
    entity_category=EntityCategory.CONFIG,
    default=1,
)
TARGET = HeadroomNumberDescription(
    key=CONF_TARGET,
    translation_key="target_charge",
    native_min_value=50,
    native_max_value=100,
    native_step=1,
    native_unit_of_measurement=PERCENTAGE,
    default=DEFAULT_TARGET_SOC_PCT,
)
ASSUMED = HeadroomNumberDescription(
    key=CONF_ASSUMED_SOC,
    translation_key="assumed_state_of_charge",
    native_min_value=0,
    native_max_value=100,
    native_step=1,
    native_unit_of_measurement=PERCENTAGE,
    mode=NumberMode.BOX,
    default=DEFAULT_ASSUMED_SOC_PCT,
)


class SettingNumber(HeadroomEntity, NumberEntity):
    """Reads and changes one setting through the runtime."""

    entity_description: HeadroomNumberDescription

    def __init__(
        self, runtime: HeadroomRuntime, item_id: str, description: HeadroomNumberDescription
    ) -> None:
        super().__init__(runtime, item_id, str(description.translation_key))
        self.entity_description = description

    @property
    def native_value(self) -> float:
        value = self.runtime.value(self.entity_description.key, self.item_id)
        return float(self.entity_description.default if value is None else value)

    async def async_set_native_value(self, value: float) -> None:
        await self.runtime.async_set_value(self.entity_description.key, value, self.item_id)


class AssumedSocNumber(SettingNumber):
    """S4: the assumed state of charge. Setting it says "the car is at this level now"."""

    @property
    def native_value(self) -> float:
        if (set_value := self.runtime.assumed.get(self.item_id)) is not None:
            return set_value[0]
        return super().native_value

    async def async_set_native_value(self, value: float) -> None:
        await self.runtime.async_set_assumed_soc(self.item_id, value)


def _make(runtime: HeadroomRuntime, item_id: str, kind: str) -> Iterable[NumberEntity]:
    if item_id == HOME:
        yield SettingNumber(runtime, item_id, HOUR_BUDGET)
    elif kind == SUBENTRY_CHARGER:
        yield SettingNumber(runtime, item_id, PRIORITY)
    elif kind == SUBENTRY_CAR:
        yield SettingNumber(runtime, item_id, TARGET)
        yield AssumedSocNumber(runtime, item_id, ASSUMED)


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback
) -> None:
    """Set up the setting numbers."""
    add_per_item(hass, entry, async_add_entities, _make)
