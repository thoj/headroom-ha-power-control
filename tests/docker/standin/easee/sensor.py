"""The charger's sensors, as easee_hass names them, plus the circuit limit and the record."""

from __future__ import annotations

from typing import Any

from homeassistant.components.sensor import SensorDeviceClass, SensorEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from custom_components.headroom.core.model import ChargerStatus

from . import StandIn, _stand_ins
from .entity import StandInEntity

# Back to the strings easee_hass's status sensor shows (chargers/easee.py, EASEE_STATUS).
STATUS = {
    ChargerStatus.DISCONNECTED: "disconnected",
    ChargerStatus.CONNECTED: "awaiting_start",
    ChargerStatus.CHARGING: "charging",
    ChargerStatus.DONE: "completed",
}


def _reason(item: StandIn) -> str:
    charger = item.charger
    if charger.car is None or charger.current_a() > 0:
        return "no_current_request" if charger.car is None else "ok"
    if charger.paused or (charger.dynamic_limit_a is not None and charger.dynamic_limit_a < 6):
        return "limited_by_charger_dynamic_limit"
    return "limited_by_circuit_dynamic_limit"


class StandInSensor(StandInEntity, SensorEntity):
    def __init__(
        self,
        item: StandIn,
        key: str,
        value: Any,
        unit: str | None = None,
        device_class: SensorDeviceClass | None = None,
        attributes: Any = None,
    ) -> None:
        super().__init__(item, key, value)
        self._attr_native_unit_of_measurement = unit
        self._attr_device_class = device_class
        self._attributes = attributes

    @property
    def native_value(self) -> Any:
        return self.value(self.item)

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        return None if self._attributes is None else self._attributes(self.item)


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    item = _stand_ins(hass)[entry.data["serial"]]
    async_add_entities(
        [
            StandInSensor(
                item,
                "status",
                lambda i: STATUS[i.charger.status()],
                attributes=lambda i: {
                    "circuit_id": int(i.circuit_id),
                    "circuit_ratedCurrent": i.circuit.rating_a,
                },
            ),
            StandInSensor(
                item,
                "power",
                lambda i: round(i.charger.power_w() / 1000, 3),
                "kW",
                SensorDeviceClass.POWER,
            ),
            StandInSensor(
                item,
                "dynamic_charger_limit",
                lambda i: i.charger.dynamic_limit_a,
                "A",
                SensorDeviceClass.CURRENT,
            ),
            StandInSensor(
                item, "current", lambda i: i.charger.current_a(), "A", SensorDeviceClass.CURRENT
            ),
            StandInSensor(
                item,
                "session_energy",
                lambda i: round(i.charger.session_energy_kwh, 3),
                "kWh",
                SensorDeviceClass.ENERGY,
            ),
            StandInSensor(item, "reason_for_no_current", _reason),
            StandInSensor(
                item,
                "dynamic_circuit_limit",
                lambda i: None if i.circuit.dynamic_a is None else i.circuit.dynamic_a[0],
                "A",
                SensorDeviceClass.CURRENT,
                attributes=lambda i: {
                    "currents": list(i.circuit.limits()),
                    "expires_at": i.circuit.expires_at.isoformat()
                    if i.circuit.expires_at
                    else None,
                    "on_offline_limit": i.circuit.on_offline,
                    "expired_at": i.circuit.expired_at.isoformat()
                    if i.circuit.expired_at
                    else None,
                },
            ),
            StandInSensor(
                item,
                "car_state_of_charge",
                lambda i: None if i.charger.car is None else round(i.charger.car.soc_pct, 1),
                "%",
                SensorDeviceClass.BATTERY,
            ),
            StandInSensor(item, "calls", lambda i: len(i.calls)),
        ]
    )
