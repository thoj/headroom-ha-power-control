from __future__ import annotations

from datetime import UTC, datetime, timedelta, timezone

import pytest

from custom_components.headroom.core.budget import (
    allowed_power_w,
    energy_kwh,
    headroom_kwh,
    house_load_w,
    projected_use_kwh,
    time_left,
    window_start,
)
from custom_components.headroom.core.model import BudgetConfig

from .helpers import TZ

HOUR = timedelta(hours=1)


def test_B1_window_is_the_local_clock_hour() -> None:
    now = datetime(2026, 1, 15, 18, 42, 17, tzinfo=TZ)
    assert window_start(now, HOUR) == datetime(2026, 1, 15, 18, 0, tzinfo=TZ)
    assert time_left(now, HOUR) == timedelta(minutes=17, seconds=43)


def test_B1_window_start_is_returned_in_utc() -> None:
    start = window_start(datetime(2026, 1, 15, 18, 42, tzinfo=TZ), HOUR)
    assert start.tzinfo is UTC


def test_N9_short_window_for_tests() -> None:
    now = datetime(2026, 1, 15, 18, 3, 30, tzinfo=TZ)
    assert window_start(now, timedelta(minutes=2)) == datetime(2026, 1, 15, 18, 2, tzinfo=TZ)
    assert window_start(now, timedelta(minutes=15)) == datetime(2026, 1, 15, 18, 0, tzinfo=TZ)


def test_M6_window_boundary_belongs_to_the_new_hour() -> None:
    now = datetime(2026, 1, 15, 19, 0, tzinfo=TZ)
    assert window_start(now, HOUR) == now
    assert time_left(now, HOUR) == HOUR


def test_B1_summer_time_starts() -> None:
    # 2026-03-29: clocks jump from 02:00 to 03:00 in Norway.
    before = datetime(2026, 3, 29, 1, 30, tzinfo=TZ)
    after = datetime(2026, 3, 29, 3, 30, tzinfo=TZ)
    assert window_start(before, HOUR) == datetime(2026, 3, 29, 1, 0, tzinfo=TZ)
    assert window_start(after, HOUR) == datetime(2026, 3, 29, 3, 0, tzinfo=TZ)
    assert time_left(after, HOUR) == timedelta(minutes=30)
    assert after.astimezone(UTC) - before.astimezone(UTC) == HOUR


def test_B1_summer_time_ends_gives_two_one_hour_windows() -> None:
    # 2026-10-25: 02:00 to 03:00 happens twice.
    first = datetime(2026, 10, 25, 2, 30, tzinfo=TZ, fold=0)
    second = datetime(2026, 10, 25, 2, 30, tzinfo=TZ, fold=1)
    assert window_start(first, HOUR) == datetime(2026, 10, 25, 0, 0, tzinfo=UTC)
    assert window_start(second, HOUR) == datetime(2026, 10, 25, 1, 0, tzinfo=UTC)
    assert time_left(first, HOUR) == time_left(second, HOUR) == timedelta(minutes=30)


def test_R3_naive_datetimes_are_refused() -> None:
    with pytest.raises(ValueError, match="timezone-aware"):
        window_start(datetime(2026, 1, 15, 18, 0), HOUR)  # noqa: DTZ001


def test_K1_projected_hour_use() -> None:
    # 2 kWh so far, 6 kW for the 30 minutes left.
    assert projected_use_kwh(2.0, 6000, timedelta(minutes=30)) == pytest.approx(5.0)


def test_M7_negative_power_counts_as_no_import() -> None:
    assert projected_use_kwh(2.0, -3000, timedelta(minutes=30)) == pytest.approx(2.0)


def test_B3_safety_margin_is_subtracted() -> None:
    budget = BudgetConfig(5.0)
    assert budget.safety_margin_kwh == 0.3
    assert budget.usable_kwh == pytest.approx(4.7)
    assert headroom_kwh(budget.usable_kwh, 4.0) == pytest.approx(0.7)


def test_B3_exactly_at_budget_is_zero_headroom() -> None:
    assert headroom_kwh(4.7, 4.7) == 0
    assert headroom_kwh(4.7, 4.8) < 0


def test_B2_budget_must_be_positive() -> None:
    with pytest.raises(ValueError, match="above 0"):
        BudgetConfig(0)
    with pytest.raises(ValueError, match="negative"):
        BudgetConfig(5, safety_margin_kwh=-1)


@pytest.mark.parametrize("minutes", [0, 7, 25])
def test_B1_window_must_divide_a_day(minutes: int) -> None:
    with pytest.raises(ValueError, match="window"):
        BudgetConfig(5, window=timedelta(minutes=minutes))


def test_B1_window_must_be_whole_minutes() -> None:
    with pytest.raises(ValueError, match="window"):
        BudgetConfig(5, window=timedelta(seconds=90))


def test_K2_house_load_is_meter_minus_controlled() -> None:
    assert house_load_w(9000, 6400) == 2600
    assert house_load_w(5000, 6400) == 0  # Never negative when readings lag.


def test_allowed_power_spreads_the_rest_of_the_budget() -> None:
    assert allowed_power_w(4.7, 2.7, timedelta(minutes=30)) == pytest.approx(4000)
    assert allowed_power_w(4.7, 5.0, timedelta(minutes=30)) < 0
    assert allowed_power_w(4.7, 0, timedelta(0)) == pytest.approx(4.7 * 3600 * 1000)


def test_energy_of_constant_power() -> None:
    assert energy_kwh(3600, timedelta(minutes=10)) == pytest.approx(0.6)


def test_B1_same_instant_in_another_time_zone_gets_its_own_window() -> None:
    # Equal instants compare equal across time zones, so the cached result must not leak.
    utc = datetime(2026, 1, 15, 12, 10, tzinfo=UTC)
    india = utc.astimezone(timezone(timedelta(hours=5, minutes=30)))
    assert window_start(utc, timedelta(hours=1)) == datetime(2026, 1, 15, 12, 0, tzinfo=UTC)
    assert window_start(india, timedelta(hours=1)) == datetime(2026, 1, 15, 11, 30, tzinfo=UTC)
