"""Telling the user when something else holds a charger in full control back (C19, S13)."""

from __future__ import annotations

from dataclasses import replace
from datetime import time

from custom_components.headroom.core import (
    BudgetConfig,
    CarConfig,
    CarReading,
    ChargerConfig,
    ChargerReading,
    ChargerStatus,
    ControlConfig,
    ControlMode,
    ControlState,
    MeterReading,
    Notify,
    Readings,
    step,
)

from .helpers import T0, TEN_S

TESLA = CarConfig("car", "Tesla", capacity_kwh=75, ready_by=time(7))
# Venstre on the real home, 2026-12-15: connected, offering 0 A, smart charging on.
HELD = ChargerReading(
    status=ChargerStatus.CONNECTED,
    power_w=0.0,
    reported_limit_a=20,
    reason="limited_by_charger_max_limit",
    smart_charging=True,
)
CHARGING = replace(HELD, status=ChargerStatus.CHARGING, power_w=4000.0, reason=None)


def config(mode: ControlMode = ControlMode.FULL) -> ControlConfig:
    venstre = ChargerConfig("v", "Venstre", car_id="car", control_mode=mode)
    return ControlConfig(BudgetConfig(10.0), (venstre,), cars=(TESLA,), safety_net=False)


def notices(
    cfg: ControlConfig, readings: list[ChargerReading], soc: float = 60.0
) -> list[tuple[int, str]]:
    """One step every 10 s per reading. Returns (step, text) for each notice."""
    state, now, found = ControlState(), T0, []
    car = {"car": CarReading(soc_pct=soc, soc_updated_at=T0)}
    for i, reading in enumerate(readings):
        result = step(cfg, state, Readings(now, MeterReading(2000, now), {"v": reading}, car))
        state, now = result.state, now + TEN_S
        found += [(i, c.reason) for c in result.commands if isinstance(c, Notify)]
    return found


def held_back(found: list[tuple[int, str]]) -> list[tuple[int, str]]:
    return [(i, text) for i, text in found if "is not charging" in text]


def test_S13_a_car_held_back_for_15_minutes_is_told_once_with_the_chargers_reason() -> None:
    found = held_back(notices(config(), [HELD] * 6 * 30))
    assert [i for i, _ in found] == [6 * 15]  # Once, 15 minutes in.
    text = found[0][1]
    assert text.startswith("Venstre is not charging Tesla although Headroom allows it")
    assert "by 07:00" in text
    assert "Venstre reports: limited by charger max limit." in text
    assert "smart charging is on" in text


def test_S13_charging_in_between_starts_the_wait_again() -> None:
    readings = [HELD] * 6 * 10 + [CHARGING] + [HELD] * 6 * 10
    assert held_back(notices(config(), readings)) == []


def test_S13_no_notice_when_the_car_needs_nothing_or_in_limits_only_mode() -> None:
    assert held_back(notices(config(), [HELD] * 6 * 20, soc=85.0)) == []
    assert held_back(notices(config(ControlMode.LIMITS_ONLY), [HELD] * 6 * 20)) == []


def test_C19_smart_charging_in_full_control_is_told_once_while_it_is_on() -> None:
    off = replace(HELD, smart_charging=False)
    found = notices(config(), [HELD] * 3 + [off] * 3 + [HELD] * 3)
    smart = [i for i, text in found if text.startswith("Smart charging is on for Venstre")]
    assert smart == [0, 6]  # Again after it was turned off and on.
    assert not [t for _, t in notices(config(ControlMode.LIMITS_ONLY), [HELD] * 3)]
