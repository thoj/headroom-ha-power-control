"""Car arithmetic (S2, S5, S8, S9, S11, S12)."""

from __future__ import annotations

from datetime import datetime, time, timedelta

import pytest

from custom_components.headroom.core import CarConfig, CarReading, DeadlineStatus
from custom_components.headroom.core.car import (
    assumed_soc,
    charging_starts,
    deadline_status,
    energy_needed_kwh,
    finish_at,
    next_at_or_after,
    real_soc,
    window_open,
)

from .helpers import T0, TZ

CAR = CarConfig("c", "Car", capacity_kwh=60)


def test_S2_real_soc_used_while_fresh() -> None:
    reading = CarReading(soc_pct=55, soc_updated_at=T0 - timedelta(hours=5, minutes=59))
    assert real_soc(reading, T0) == 55


def test_S2_S3_stale_or_missing_soc_is_not_used() -> None:
    assert real_soc(CarReading(soc_pct=55, soc_updated_at=T0 - timedelta(hours=7)), T0) is None
    assert real_soc(CarReading(), T0) is None
    assert real_soc(None, T0) is None


def test_S5_assumed_soc_moves_up_with_energy() -> None:
    # 10 kWh from the grid at 90 % is 9 kWh in a 60 kWh battery: 15 points.
    assert assumed_soc(40, 10, CAR) == pytest.approx(55)
    assert assumed_soc(95, 10, CAR) == 100


def test_S8_energy_needed() -> None:
    assert energy_needed_kwh(50, CAR) == pytest.approx(30 / 100 * 60 / 0.9)
    assert energy_needed_kwh(90, CAR) == 0


def test_next_at_or_after_today_tomorrow_and_summer_time() -> None:
    assert next_at_or_after(time(19), T0) == T0.replace(hour=19)
    assert next_at_or_after(time(18), T0) == T0
    assert next_at_or_after(time(7), T0) == T0.replace(day=16, hour=7)
    before_switch = datetime(2026, 3, 28, 23, 0, tzinfo=TZ)
    morning = next_at_or_after(time(7), before_switch)
    assert morning.isoformat() == "2026-03-29T07:00:00+02:00"


def test_S12_window_open_without_not_before() -> None:
    assert window_open(CAR, T0)


@pytest.mark.parametrize(
    ("hour", "open_"), [(17, False), (21, False), (22, True), (2, True), (6, True), (7, False)]
)
def test_S12_window_runs_past_midnight(hour: int, open_: bool) -> None:
    car = CarConfig("c", "Car", capacity_kwh=60, not_before=time(22), ready_by=time(7))
    assert window_open(car, T0.replace(hour=hour)) is open_


def test_S12_charging_starts_at_not_before() -> None:
    car = CarConfig("c", "Car", capacity_kwh=60, not_before=time(22))
    assert charging_starts(car, T0) == T0.replace(hour=22)
    assert charging_starts(car, T0.replace(hour=23)) == T0.replace(hour=23)


def _status(needed: float, previous: DeadlineStatus = DeadlineStatus.ON_TRACK) -> DeadlineStatus:
    # 10 hours left; 2.4 kW at the minimum (24 kWh), 6.4 kW at the maximum (64 kWh).
    return deadline_status(
        needed,
        min_power_w=2400,
        max_power_w=6400,
        starts=T0,
        ready_by=T0 + timedelta(hours=10),
        previous=previous,
    )


def test_S9_deadline_status() -> None:
    assert _status(0) is DeadlineStatus.ON_TRACK
    assert _status(20) is DeadlineStatus.ON_TRACK
    assert _status(30) is DeadlineStatus.AT_RISK
    assert _status(70) is DeadlineStatus.WILL_MISS


def test_S9_at_risk_needs_a_margin_to_return_on_track() -> None:
    assert _status(23, DeadlineStatus.AT_RISK) is DeadlineStatus.AT_RISK
    assert _status(21, DeadlineStatus.AT_RISK) is DeadlineStatus.ON_TRACK


def test_S9_no_time_left_will_miss() -> None:
    late = deadline_status(
        1,
        min_power_w=2400,
        max_power_w=6400,
        starts=T0,
        ready_by=T0 - timedelta(minutes=1),
        previous=DeadlineStatus.ON_TRACK,
    )
    assert late is DeadlineStatus.WILL_MISS


def test_S11_finish_time() -> None:
    assert finish_at(10, 5000, T0) == T0 + timedelta(hours=2)
    assert finish_at(10, 0, T0) is None
    assert finish_at(0, 0, T0) is None  # Nothing left: no finish time to show.
