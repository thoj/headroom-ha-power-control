"""Builders that keep the unit tests short."""

from __future__ import annotations

from collections.abc import Iterable
from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from custom_components.headroom.core import (
    BudgetConfig,
    ChargerConfig,
    ChargerReading,
    ChargerStatus,
    Command,
    ControlConfig,
    ControlState,
    MeterReading,
    Readings,
    StepResult,
    step,
)

TZ = ZoneInfo("Europe/Oslo")
T0 = datetime(2026, 1, 15, 18, 0, tzinfo=TZ)
TEN_S = timedelta(seconds=10)


def garage(**kwargs: Any) -> ChargerConfig:
    return ChargerConfig(id="g", name="Garage", **kwargs)


def config(
    budget: float = 10.0, chargers: Iterable[ChargerConfig] | None = None, **kwargs: Any
) -> ControlConfig:
    kwargs.setdefault("safety_net", False)  # The safety net has tests of its own.
    return ControlConfig(
        BudgetConfig(budget, **kwargs.pop("budget_kwargs", {})),
        tuple(chargers) if chargers is not None else (garage(),),
        **kwargs,
    )


def charging(
    limit: float | None = 16,
    power_w: float | None = None,
    status: ChargerStatus = ChargerStatus.CHARGING,
    online: bool = True,
) -> ChargerReading:
    if power_w is None:
        power_w = (limit if limit is not None else 32) * 398.0
    return ChargerReading(status=status, power_w=power_w, reported_limit_a=limit, online=online)


def readings(
    now: datetime,
    meter_w: float | None,
    chargers: dict[str, ChargerReading] | None = None,
    hour_kwh: float | None = None,
    meter_at: datetime | None = None,
) -> Readings:
    meter = None if meter_w is None else MeterReading(meter_w, meter_at or now, hour_kwh)
    return Readings(now, meter, chargers if chargers is not None else {})


def run_constant(
    cfg: ControlConfig,
    start: datetime,
    duration: timedelta,
    meter_w: float,
    chargers: dict[str, ChargerReading],
    state: ControlState | None = None,
    hour_kwh: float | None = None,
) -> tuple[ControlState, list[tuple[datetime, Command]], StepResult]:
    """Step every 10 s with the same readings. Returns the state, timed commands and last result."""
    state = state or ControlState()
    sent: list[tuple[datetime, Command]] = []
    now = start
    result = None
    while now <= start + duration:
        result = step(cfg, state, readings(now, meter_w, chargers, hour_kwh))
        state = result.state
        sent += [(now, c) for c in result.commands]
        now += TEN_S
    assert result is not None
    return state, sent, result
