"""The generic type in Home Assistant: any charger whose current is a writable number (G2, G3).

The setup picks the number (``number`` or ``input_number``, in A), a power sensor, and
optionally a status entity and a switch that allows charging while on. With no status entity
the charger is charging while it draws power, and connected otherwise.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

import probatio as vol
from homeassistant.core import HomeAssistant
from homeassistant.helpers import selector as sel

from ..const import (
    CHARGER_GENERIC,
    CONF_ITEM_POWER,
    CONF_LIMIT_ENTITY,
    CONF_MAX_A,
    CONF_MIN_A,
    CONF_STATUS,
    CONF_SWITCH_ENTITY,
    CONF_ZERO_STOPS,
    FIXED_PHASE_MODES,
    POWER_UNITS,
)
from ..core import ChargerReading, ChargerStatus
from ..core.const import NOT_DRAWING_W
from ..form import entity_picker, unit_ok
from ..readers import UNUSABLE, number
from .base import BoundCharger, ChargerDriver
from .generic_actions import GenericActions

CURRENT_UNITS = {"A": 1.0}

# G3: status words chargers commonly report, after lower case with spaces and hyphens as
# underscores (OCPP's states among them). Other words, and these connected ones, count as
# charging while the charger draws power.
STATUS_WORDS: Mapping[str, ChargerStatus] = {
    **dict.fromkeys(
        ("disconnected", "unplugged", "not_connected", "no_car", "no_vehicle", "available"),
        ChargerStatus.DISCONNECTED,
    ),
    **dict.fromkeys(
        (
            "connected",
            "plugged",
            "plugged_in",
            "preparing",
            "ready",
            "waiting",
            "paused",
            "suspended",
            "suspended_ev",
            "suspended_evse",
            "finishing",
        ),
        ChargerStatus.CONNECTED,
    ),
    "charging": ChargerStatus.CHARGING,
    **dict.fromkeys(("completed", "complete", "finished", "charged", "full"), ChargerStatus.DONE),
    **dict.fromkeys(("error", "fault", "faulted"), ChargerStatus.UNAVAILABLE),
}


def _word(state: str) -> str:
    return state.strip().lower().replace(" ", "_").replace("-", "_")


class GenericCharger(BoundCharger):
    """One generic charger."""

    def __init__(self, data: Mapping[str, Any]) -> None:
        self.actions = GenericActions.from_data(data)
        self.limit = str(data[CONF_LIMIT_ENTITY])
        self.power = str(data[CONF_ITEM_POWER])
        self.status = str(data[CONF_STATUS]) if data.get(CONF_STATUS) else None
        self.switch = str(data[CONF_SWITCH_ENTITY]) if data.get(CONF_SWITCH_ENTITY) else None

    def read(self, hass: HomeAssistant) -> ChargerReading:
        limit = number(hass.states.get(self.limit))
        if limit is None:  # K7: the number is how it is controlled.
            return ChargerReading(status=ChargerStatus.UNAVAILABLE, online=False)
        power = hass.states.get(self.power)
        power_w = number(power, POWER_UNITS) or 0.0
        status = self._status(hass, power_w >= NOT_DRAWING_W)
        return ChargerReading(
            status=status,
            power_w=power_w,
            power_changed_at=power.last_changed if power is not None else None,
            reported_limit_a=limit,
            online=status is not ChargerStatus.UNAVAILABLE,
        )

    def _status(self, hass: HomeAssistant, drawing: bool) -> ChargerStatus:
        by_power = ChargerStatus.CHARGING if drawing else ChargerStatus.CONNECTED
        if self.status is None:
            return by_power
        state = hass.states.get(self.status)
        if state is None or state.state in UNUSABLE:
            return ChargerStatus.UNAVAILABLE
        if self.status.startswith("binary_sensor."):  # On while a car is plugged in.
            return by_power if state.state == "on" else ChargerStatus.DISCONNECTED
        found = STATUS_WORDS.get(_word(state.state))
        return by_power if found in (None, ChargerStatus.CONNECTED) else found

    def diagnostics(self) -> dict[str, Any]:
        return {
            "limit_entity": self.limit,
            "power_entity": self.power,
            "status_entity": self.status,
            "charge_switch_entity": self.switch,
        }


def _range(hass: HomeAssistant, entity_id: str) -> tuple[float | None, float | None]:
    state = hass.states.get(entity_id)
    if state is None:
        return None, None

    def attribute(key: str) -> float | None:
        try:
            return float(state.attributes[key])
        except (KeyError, TypeError, ValueError):
            return None

    return attribute("min"), attribute("max")


class GenericDriver(ChargerDriver):
    """A charger whose current is a writable number entity (G2)."""

    key = CHARGER_GENERIC
    identity = CONF_LIMIT_ENTITY
    phase_modes = FIXED_PHASE_MODES  # G5: no circuit limit, so no phase switching.

    def bind(self, hass: HomeAssistant, data: Mapping[str, Any]) -> GenericCharger:
        return GenericCharger(data)

    def fields(self, hass: HomeAssistant) -> dict[Any, Any]:
        return {
            vol.Required(CONF_LIMIT_ENTITY): sel.EntitySelector(
                sel.EntitySelectorConfig(domain=["number", "input_number"])
            ),
            vol.Required(CONF_ITEM_POWER): entity_picker(hass, POWER_UNITS, "power"),
            vol.Optional(CONF_STATUS): sel.EntitySelector(
                sel.EntitySelectorConfig(domain=["sensor", "binary_sensor"])
            ),
            vol.Optional(CONF_SWITCH_ENTITY): sel.EntitySelector(
                sel.EntitySelectorConfig(domain=["switch", "input_boolean"])
            ),
        }

    def check(self, hass: HomeAssistant, data: Mapping[str, Any]) -> dict[str, str]:
        limit = str(data[CONF_LIMIT_ENTITY])
        if not unit_ok(hass, limit, CURRENT_UNITS):
            return {CONF_LIMIT_ENTITY: "bad_current_unit"}
        if not unit_ok(hass, data.get(CONF_ITEM_POWER), POWER_UNITS):
            return {CONF_ITEM_POWER: "bad_power_unit"}
        low, high = _range(hass, limit)
        if high is not None and float(data.get(CONF_MAX_A, 16)) > high:
            return {CONF_MAX_A: "above_entity_max"}
        if low is not None and float(data.get(CONF_MIN_A, 6)) < low:
            return {CONF_MIN_A: "below_entity_min"}
        return {}

    def finish(self, hass: HomeAssistant, data: dict[str, Any]) -> dict[str, Any]:
        """G4: a number that goes down to 0 A can stop charging that way."""
        low, _ = _range(hass, str(data[CONF_LIMIT_ENTITY]))
        return data | {CONF_ZERO_STOPS: low is not None and low <= 0}
