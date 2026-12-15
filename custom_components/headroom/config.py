"""Turn the config entry's settings into the core's ``ControlConfig`` (E1 to E3).

No Home Assistant imports: the entry is passed in as plain mappings, so the setup flow, the
control loop and the tests all build the config the same way. Every check lives in the core's
config classes, which raise ``ValueError``; the flows show that message to the user.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import time, timedelta
from typing import Any

from .chargers import traits_for
from .const import (
    BUDGET_DYNAMIC,
    CONF_ASSUMED_SOC,
    CONF_AT_RISK_FIRST,
    CONF_BUDGET_MODE,
    CONF_CAPACITY,
    CONF_CAR,
    CONF_CEILING,
    CONF_CONTROL_MODE,
    CONF_EFFICIENCY,
    CONF_HOUR_BUDGET,
    CONF_LOWEST,
    CONF_MARGIN,
    CONF_MAX_A,
    CONF_MAX_DOWN,
    CONF_MAX_OFF,
    CONF_MIN_A,
    CONF_MIN_NORMAL,
    CONF_MIN_OFF,
    CONF_MIN_ON,
    CONF_NAME,
    CONF_NOT_BEFORE,
    CONF_OFFLINE_LIMIT,
    CONF_PHASE_MODE,
    CONF_PRIORITY,
    CONF_RATED_W,
    CONF_READY_BY,
    CONF_SAFETY_NET,
    CONF_SETBACK,
    CONF_SHED_AFTER_PAUSE,
    CONF_SHED_ORDER,
    CONF_TARGET,
    CONF_TARIFF_STEPS,
    CONF_TURN_DOWN,
    CONF_VOLTAGE,
    CONF_WINDOW_MIN,
    DEFAULT_TARIFF_STEPS_TEXT,
    DEFAULT_WINDOW_MIN,
    NO_CAR,
    SUBENTRY_CAR,
    SUBENTRY_CHARGER,
    SUBENTRY_LOAD,
    SUBENTRY_THERMOSTAT,
)
from .core import (
    BudgetConfig,
    CarConfig,
    ChargerConfig,
    ControlConfig,
    ControlMode,
    LoadConfig,
    PhaseMode,
    ThermostatConfig,
)
from .core.const import (
    DEFAULT_ASSUMED_SOC_PCT,
    DEFAULT_EFFICIENCY,
    DEFAULT_LOWEST_ROOM_C,
    DEFAULT_MAX_CURRENT_A,
    DEFAULT_SAFETY_MARGIN_KWH,
    DEFAULT_TARGET_SOC_PCT,
    DEFAULT_TURN_DOWN_C,
    MIN_CURRENT_A,
)

PHASE_MODE = {"one": PhaseMode.ONE, "three": PhaseMode.THREE, "switchable": PhaseMode.SWITCHABLE}
CONTROL_MODE = {"full": ControlMode.FULL, "limits_only": ControlMode.LIMITS_ONLY}


@dataclass(frozen=True)
class Item:
    """One subentry, as the config entry holds it."""

    id: str
    type: str
    title: str
    data: Mapping[str, Any]


def parse_tariff_steps(text: str) -> tuple[float, ...]:
    """Read "2, 5, 10" as rising kWh limits. Raises ValueError with a plain message."""
    try:
        steps = tuple(float(part) for part in text.replace(";", ",").split(",") if part.strip())
    except ValueError:
        raise ValueError(
            f"tariff steps must be numbers separated by commas, not {text!r}"
        ) from None
    return steps


def parse_time(value: str | None) -> time | None:
    """Read "07:00" or "07:00:00" from a time selector; empty means none."""
    return time.fromisoformat(value) if value else None


def budget_config(settings: Mapping[str, Any]) -> BudgetConfig:
    """The budget from the merged entry data and options."""
    ceiling = settings.get(CONF_CEILING)
    return BudgetConfig(
        hour_budget_kwh=float(settings[CONF_HOUR_BUDGET]),
        safety_margin_kwh=float(settings.get(CONF_MARGIN, DEFAULT_SAFETY_MARGIN_KWH)),
        window=timedelta(minutes=int(settings.get(CONF_WINDOW_MIN, DEFAULT_WINDOW_MIN))),
        dynamic=settings.get(CONF_BUDGET_MODE) == BUDGET_DYNAMIC,
        tariff_steps_kwh=parse_tariff_steps(
            str(settings.get(CONF_TARIFF_STEPS, DEFAULT_TARIFF_STEPS_TEXT))
        ),
        ceiling_kwh=None if ceiling in (None, "") else float(ceiling),
    )


def charger_config(item_id: str, data: Mapping[str, Any]) -> ChargerConfig:
    """One charger subentry."""
    car = data.get(CONF_CAR)
    return ChargerConfig(
        id=item_id,
        name=str(data[CONF_NAME]),
        phase_mode=PHASE_MODE[str(data.get(CONF_PHASE_MODE, "three"))],
        voltage=int(data.get(CONF_VOLTAGE, 230)),
        min_current_a=int(data.get(CONF_MIN_A, MIN_CURRENT_A)),
        max_current_a=int(data.get(CONF_MAX_A, DEFAULT_MAX_CURRENT_A)),
        priority=int(data.get(CONF_PRIORITY, 1)),
        control_mode=CONTROL_MODE[str(data.get(CONF_CONTROL_MODE, "full"))],
        car_id=None if car in (None, "", NO_CAR) else str(car),
        traits=traits_for(data),  # G1: what its type can do.
    )


def car_config(item_id: str, data: Mapping[str, Any]) -> CarConfig:
    """One car subentry. Percentages are whole numbers in the form, a fraction in the core."""
    return CarConfig(
        id=item_id,
        name=str(data[CONF_NAME]),
        capacity_kwh=float(data[CONF_CAPACITY]),
        assumed_soc_pct=float(data.get(CONF_ASSUMED_SOC, DEFAULT_ASSUMED_SOC_PCT)),
        target_pct=float(data.get(CONF_TARGET, DEFAULT_TARGET_SOC_PCT)),
        ready_by=parse_time(data.get(CONF_READY_BY)) or time(7, 0),
        efficiency=float(data.get(CONF_EFFICIENCY, DEFAULT_EFFICIENCY * 100)) / 100,
        not_before=parse_time(data.get(CONF_NOT_BEFORE)),
    )


def _minutes(data: Mapping[str, Any], key: str, default: int) -> timedelta:
    return timedelta(minutes=float(data.get(key, default)))


def load_config(item_id: str, data: Mapping[str, Any]) -> LoadConfig:
    """One load subentry."""
    return LoadConfig(
        id=item_id,
        name=str(data[CONF_NAME]),
        rated_power_w=float(data[CONF_RATED_W]),
        shed_order=int(data.get(CONF_SHED_ORDER, 1)),
        min_off=_minutes(data, CONF_MIN_OFF, 5),
        max_off=_minutes(data, CONF_MAX_OFF, 60),
        min_on=_minutes(data, CONF_MIN_ON, 15),
    )


def thermostat_config(item_id: str, data: Mapping[str, Any]) -> ThermostatConfig:
    """One thermostat subentry."""
    setback = data.get(CONF_SETBACK)
    return ThermostatConfig(
        id=item_id,
        name=str(data[CONF_NAME]),
        rated_power_w=float(data[CONF_RATED_W]),
        shed_order=int(data.get(CONF_SHED_ORDER, 1)),
        turn_down_c=float(data.get(CONF_TURN_DOWN, DEFAULT_TURN_DOWN_C)),
        setback_c=None if setback in (None, "") else float(setback),
        lowest_room_c=float(data.get(CONF_LOWEST, DEFAULT_LOWEST_ROOM_C)),
        max_down=_minutes(data, CONF_MAX_DOWN, 60),
        min_normal=_minutes(data, CONF_MIN_NORMAL, 15),
    )


def control_config(settings: Mapping[str, Any], items: Iterable[Item]) -> ControlConfig:
    """The whole install. ``settings`` is the entry data with the options laid over it.

    Circuits are not set up here: the control loop learns each charger's circuit and its
    rating at run time, for a type that has circuits (the Easee status entity).
    """
    items = list(items)
    offline = settings.get(CONF_OFFLINE_LIMIT)
    return ControlConfig(
        budget=budget_config(settings),
        chargers=tuple(charger_config(i.id, i.data) for i in items if i.type == SUBENTRY_CHARGER),
        cars=tuple(car_config(i.id, i.data) for i in items if i.type == SUBENTRY_CAR),
        loads=tuple(load_config(i.id, i.data) for i in items if i.type == SUBENTRY_LOAD),
        thermostats=tuple(
            thermostat_config(i.id, i.data) for i in items if i.type == SUBENTRY_THERMOSTAT
        ),
        at_risk_first=bool(settings.get(CONF_AT_RISK_FIRST, True)),
        shed_after_pause=bool(settings.get(CONF_SHED_AFTER_PAUSE, False)),
        safety_net=bool(settings.get(CONF_SAFETY_NET, True)),
        offline_limit_a=None if offline in (None, "") else int(offline),
    )


def next_number(items: Iterable[Item], types: Iterable[str], key: str) -> int:
    """The default priority or shed order for a new item: after every one there is."""
    kinds = set(types)
    used = [int(i.data.get(key, 0)) for i in items if i.type in kinds]
    return max(used, default=0) + 1
