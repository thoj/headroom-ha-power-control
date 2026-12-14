"""The charger's online sensor, as easee_hass names it."""

from __future__ import annotations

from homeassistant.components.binary_sensor import BinarySensorDeviceClass, BinarySensorEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.util import dt as dt_util

from . import _stand_ins
from .entity import StandInEntity


class Online(StandInEntity, BinarySensorEntity):
    _attr_device_class = BinarySensorDeviceClass.CONNECTIVITY
    extra_state_attributes = None

    @property
    def is_on(self) -> bool:
        return bool(self.value(self.item))


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    item = _stand_ins(hass)[entry.data["serial"]]
    async_add_entities([Online(item, "online", lambda i: not i.charger.offline(dt_util.utcnow()))])
