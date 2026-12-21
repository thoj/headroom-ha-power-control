"""Read Home Assistant entities into the core's readings (the read side).

Each reader turns entity states into the core's frozen readings. Unavailable or unknown
states never raise: the meter gives None (safe mode, K6), a load or thermostat is skipped
(L9, T11). Each charger type reads its own charger (``chargers/``), with ``number`` from here.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime
from typing import Any

from homeassistant.const import STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.core import HomeAssistant, State

from .const import (
    CONF_ENTITY,
    CONF_HOUR,
    CONF_ITEM_POWER,
    CONF_PEAKS,
    CONF_POWER,
    CONF_SOC,
    CONF_THRESHOLD,
    ENERGY_UNITS,
    POWER_UNITS,
)
from .core import (
    CarReading,
    LoadReading,
    MeterReading,
    ThermostatReading,
)

UNUSABLE = frozenset({STATE_UNAVAILABLE, STATE_UNKNOWN, "", "none"})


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
    power = _power_state(hass, data)
    return LoadReading(
        is_on=is_on,
        power_w=number(power, POWER_UNITS),
        power_changed_at=_latest(state, power),
    )


def read_thermostat(hass: HomeAssistant, data: Mapping[str, Any]) -> ThermostatReading:
    """T4, T11: mode, target, room temperature and whether it is heating."""
    state = hass.states.get(str(data[CONF_ENTITY]))
    if state is None or state.state in UNUSABLE:
        return ThermostatReading(hvac_mode="", target_c=None, available=False)
    action = state.attributes.get("hvac_action")
    power = _power_state(hass, data)
    return ThermostatReading(
        hvac_mode=state.state,
        target_c=_float(state.attributes.get("temperature")),
        room_c=_float(state.attributes.get("current_temperature")),
        heating=None if action is None else action == "heating",
        power_w=number(power, POWER_UNITS),
        # Without a power entity the draw follows hvac_action, an attribute: last_updated.
        power_changed_at=power.last_changed if power is not None else state.last_updated,
    )


def _power_state(hass: HomeAssistant, data: Mapping[str, Any]) -> State | None:
    entity_id = data.get(CONF_ITEM_POWER)
    return hass.states.get(entity_id) if entity_id else None


def _latest(*states: State | None) -> datetime | None:
    """K2: when the latest of these entities last changed, the time a draw moved."""
    return max((s.last_changed for s in states if s is not None), default=None)


def _float(value: Any) -> float | None:
    try:
        return None if value is None else float(value)
    except (TypeError, ValueError):
        return None
