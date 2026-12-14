"""Read Home Assistant entities into the core's readings (the four interfaces, read side).

Each reader turns entity states into the core's frozen readings. Unavailable or unknown
states never raise: the meter gives None (safe mode, K6), a charger reads as unavailable
(K7), a load or thermostat is skipped (L9, T11).
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from homeassistant.const import STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.core import HomeAssistant, State
from homeassistant.helpers import device_registry as dr

from .const import (
    CONF_DEVICE,
    CONF_ENTITY,
    CONF_HOUR,
    CONF_ITEM_POWER,
    CONF_PEAKS,
    CONF_POWER,
    CONF_SOC,
    CONF_STATUS,
    CONF_THRESHOLD,
    ENERGY_UNITS,
    POWER_UNITS,
)
from .core import (
    CarReading,
    ChargerReading,
    ChargerStatus,
    LoadReading,
    MeterReading,
    ThermostatReading,
)
from .devices import charger_entities as roles_of
from .devices import charger_id_of

UNUSABLE = frozenset({STATE_UNAVAILABLE, STATE_UNKNOWN, "", "none"})

# easee_hass status sensor states (its translation keys). Easee has no paused status: after
# a pause it reports awaiting_start. An error is treated like an offline charger (K7).
EASEE_STATUS: Mapping[str, ChargerStatus] = {
    "disconnected": ChargerStatus.DISCONNECTED,
    "awaiting_start": ChargerStatus.CONNECTED,
    "ready_to_charge": ChargerStatus.CONNECTED,
    "awaiting_authorization": ChargerStatus.CONNECTED,
    "awaiting_authentication": ChargerStatus.CONNECTED,
    "deauthenticating": ChargerStatus.CONNECTED,
    "charging": ChargerStatus.CHARGING,
    "completed": ChargerStatus.DONE,
    "error": ChargerStatus.UNAVAILABLE,
}

# Attributes of easee_hass's status sensor that name the charger's circuit (probe 0.0.3).
ATTR_CIRCUIT_ID = "circuit_id"
ATTR_CIRCUIT_RATING = "circuit_ratedCurrent"


def number(state: State | None, units: Mapping[str, float] | None = None) -> float | None:
    """The state as a number, scaled by its unit when ``units`` is given; None if unusable."""
    if state is None or state.state in UNUSABLE:
        return None
    try:
        value = float(state.state)
    except ValueError:
        return None
    if units is None:
        return value
    factor = units.get(str(state.attributes.get("unit_of_measurement", "")))
    return None if factor is None else value * factor


@dataclass
class ChargerEntities:
    """The entities of one charger: picked in setup, the rest found from its device."""

    serial: str | None
    status: str
    power: str
    roles: dict[str, str] = field(default_factory=dict)

    def get(self, hass: HomeAssistant, role: str) -> State | None:
        entity_id = self.roles.get(role)
        return hass.states.get(entity_id) if entity_id else None


def read_meter(hass: HomeAssistant, settings: Mapping[str, Any]) -> MeterReading | None:
    """M1 to M4. None when the power entity is unusable, which starts safe mode (K6)."""
    power = hass.states.get(str(settings[CONF_POWER]))
    power_w = number(power, POWER_UNITS)
    if power is None or power_w is None:
        return None
    peaks: tuple[float, ...] | None = None
    if ids := settings.get(CONF_PEAKS):
        values = [number(hass.states.get(i), ENERGY_UNITS) for i in ids]
        peaks = tuple(v for v in values if v is not None) if None not in values else None
    return MeterReading(
        power_w=power_w,
        # Same-value writes count: last_reported moves on them, last_changed does not (Q3).
        updated_at=power.last_reported,
        hour_import_kwh=_optional(hass, settings.get(CONF_HOUR)),
        month_threshold_kwh=_optional(hass, settings.get(CONF_THRESHOLD)),
        month_peaks_kwh=peaks,
    )


def _optional(hass: HomeAssistant, entity_id: str | None) -> float | None:
    return number(hass.states.get(entity_id), ENERGY_UNITS) if entity_id else None


def read_charger(hass: HomeAssistant, entities: ChargerEntities) -> ChargerReading:
    """One charger. Unknown status values count as connected; unusable as unavailable."""
    status_state = hass.states.get(entities.status)
    online_state = entities.get(hass, "online")
    online = online_state is None or online_state.state != "off"
    if status_state is None or status_state.state in UNUSABLE or not online:
        return ChargerReading(status=ChargerStatus.UNAVAILABLE, online=False)
    status = EASEE_STATUS.get(status_state.state.lower(), ChargerStatus.CONNECTED)
    return ChargerReading(
        status=status,
        power_w=number(hass.states.get(entities.power), POWER_UNITS) or 0.0,
        reported_limit_a=number(entities.get(hass, "dynamic_limit")),
        online=status is not ChargerStatus.UNAVAILABLE,
        session_energy_kwh=number(entities.get(hass, "session_energy"), ENERGY_UNITS),
        current_a=number(entities.get(hass, "current")),
    )


def charger_circuit(hass: HomeAssistant, entities: ChargerEntities) -> tuple[str, float] | None:
    """The charger's circuit id and rating from its status attributes, when it gives them."""
    state = hass.states.get(entities.status)
    if state is None:
        return None
    circuit = state.attributes.get(ATTR_CIRCUIT_ID)
    rating = state.attributes.get(ATTR_CIRCUIT_RATING)
    try:
        return (str(circuit), float(rating)) if circuit is not None and rating else None
    except (TypeError, ValueError):
        return None


def read_car(
    hass: HomeAssistant,
    data: Mapping[str, Any],
    assumed: tuple[float, datetime] | None,
) -> CarReading:
    """S2 to S4: the car's own state of charge, and the last assumed value set."""
    state = hass.states.get(data[CONF_SOC]) if data.get(CONF_SOC) else None
    soc = number(state)
    return CarReading(
        soc_pct=soc,
        soc_updated_at=state.last_reported if state is not None and soc is not None else None,
        assumed_set_pct=assumed[0] if assumed else None,
        assumed_set_at=assumed[1] if assumed else None,
    )


def read_load(hass: HomeAssistant, data: Mapping[str, Any]) -> LoadReading:
    """L9: ``is_on`` is None while the switch is unavailable."""
    state = hass.states.get(str(data[CONF_ENTITY]))
    is_on = None if state is None or state.state not in ("on", "off") else state.state == "on"
    return LoadReading(is_on=is_on, power_w=_power(hass, data))


def read_thermostat(hass: HomeAssistant, data: Mapping[str, Any]) -> ThermostatReading:
    """T4, T11: mode, target, room temperature and whether it is heating."""
    state = hass.states.get(str(data[CONF_ENTITY]))
    if state is None or state.state in UNUSABLE:
        return ThermostatReading(hvac_mode="", target_c=None, available=False)
    action = state.attributes.get("hvac_action")
    return ThermostatReading(
        hvac_mode=state.state,
        target_c=_float(state.attributes.get("temperature")),
        room_c=_float(state.attributes.get("current_temperature")),
        heating=None if action is None else action == "heating",
        power_w=_power(hass, data),
    )


def _power(hass: HomeAssistant, data: Mapping[str, Any]) -> float | None:
    entity_id = data.get(CONF_ITEM_POWER)
    return number(hass.states.get(entity_id), POWER_UNITS) if entity_id else None


def _float(value: Any) -> float | None:
    try:
        return None if value is None else float(value)
    except (TypeError, ValueError):
        return None


def charger_entities(hass: HomeAssistant, data: Mapping[str, Any]) -> ChargerEntities:
    """Resolve one charger subentry's entities."""
    device_id = str(data[CONF_DEVICE])
    return ChargerEntities(
        serial=charger_id_of(dr.async_get(hass).async_get(device_id)),
        status=str(data[CONF_STATUS]),
        power=str(data[CONF_ITEM_POWER]),
        roles=roles_of(hass, device_id),
    )
