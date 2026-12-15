"""The month's peaks, tariff step and effective hour budget (B4 to B10)."""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import datetime, timedelta

import pytest

from custom_components.headroom.core import BudgetConfig, ControlState, MeterReading, step
from custom_components.headroom.core.month import (
    add_window_total,
    month_budget,
    month_key,
    step_limit,
    three_peak_average,
)

from .helpers import TZ, config, readings

DYNAMIC = BudgetConfig(5.0, dynamic=True)
DAY1, DAY2, DAY3, DAY4 = "2026-01-05", "2026-01-06", "2026-01-07", "2026-01-08"


def at(day: int, hour: int, minute: int = 0, month: int = 1) -> datetime:
    return datetime(2026, month, day, hour, minute, tzinfo=TZ)


# ---------------------------------------------------------------- settings


def test_B4_default_tariff_steps() -> None:
    assert BudgetConfig(5.0).tariff_steps_kwh == (2.0, 5.0, 10.0, 15.0, 20.0, 25.0)


@pytest.mark.parametrize("steps", [(), (0.0, 5.0), (5.0, 2.0), (5.0, 5.0)])
def test_B4_tariff_steps_must_rise(steps: tuple[float, ...]) -> None:
    with pytest.raises(ValueError, match="tariff steps"):
        BudgetConfig(5.0, tariff_steps_kwh=steps)


def test_B9_ceiling_cannot_be_below_the_static_budget() -> None:
    with pytest.raises(ValueError, match="ceiling"):
        BudgetConfig(5.0, ceiling_kwh=4.0)


# ---------------------------------------------------------------- peaks


def test_B7_three_peaks_on_different_days() -> None:
    peaks: tuple[tuple[str, float], ...] = ()
    hour: str | None = None
    kwh = 0.0
    for start, total in [
        (at(5, 17), 6.0),
        (at(5, 18), 8.0),  # Same day: only the highest hour counts.
        (at(6, 18), 4.0),
        (at(7, 18), 3.0),
        (at(8, 18), 5.0),
    ]:
        peaks, hour, kwh = add_window_total(peaks, hour, kwh, start, total, TZ)
    assert dict(peaks) == {DAY1: 8.0, DAY2: 4.0, DAY3: 3.0, DAY4: 5.0}
    assert three_peak_average(dict(peaks).values()) == pytest.approx((8 + 5 + 4) / 3)


def test_B7_short_windows_add_up_into_their_clock_hour() -> None:
    peaks: tuple[tuple[str, float], ...] = ()
    hour: str | None = None
    kwh = 0.0
    for minute in (0, 15, 30, 45):
        peaks, hour, kwh = add_window_total(peaks, hour, kwh, at(5, 18, minute), 1.5, TZ)
    peaks, hour, kwh = add_window_total(peaks, hour, kwh, at(5, 19), 1.0, TZ)
    assert dict(peaks) == {DAY1: 6.0}


def test_B7_days_follow_the_local_clock() -> None:
    # 23:30 local on the 5th is 22:30 UTC: still the 5th.
    peaks, _hour, _kwh = add_window_total((), None, 0.0, at(5, 23), 4.0, TZ)
    assert dict(peaks) == {DAY1: 4.0}


def test_B7_fewer_than_three_days_count_the_missing_ones_as_zero() -> None:
    assert three_peak_average([15.0]) == 5.0
    assert three_peak_average([]) == 0.0


def test_B10_a_new_month_drops_the_last_months_peaks() -> None:
    peaks = (("2026-01-30", 9.0), ("2026-01-31", 8.0))
    peaks, _hour, _kwh = add_window_total(peaks, None, 0.0, at(1, 0, month=2), 2.0, TZ)
    assert dict(peaks) == {"2026-02-01": 2.0}


def test_month_key_is_local() -> None:
    assert month_key(at(1, 0, month=2)) == "2026-02"


# ---------------------------------------------------------------- step and budget


@pytest.mark.parametrize(
    ("average", "limit"), [(0.0, 2.0), (2.0, 2.0), (5.0, 5.0), (6.1, 10.0), (24.9, 25.0)]
)
def test_B5_step_limit(average: float, limit: float) -> None:
    assert step_limit(average, DYNAMIC.tariff_steps_kwh) == limit


def test_B5_past_the_last_step_the_limit_is_the_average() -> None:
    assert step_limit(31.0, DYNAMIC.tariff_steps_kwh) == 31.0


def test_B2_static_mode_ignores_the_month() -> None:
    month = month_budget(BudgetConfig(5.0), {DAY1: 9.0, DAY2: 9.0, DAY3: 9.0}, DAY4, True)
    assert month.budget_kwh == 5.0
    assert month.source == "static"


def test_B2_static_mode_still_shows_the_month() -> None:
    """Seen on the real home, 2026-12-15: the month sensors were Unknown in static mode."""
    month = month_budget(BudgetConfig(10.0), {}, DAY1, False, 15.0, (15.64, 13.50, 15.55))
    assert month.budget_kwh == 10.0  # The budget stays static.
    assert month.average_kwh == pytest.approx(14.897, abs=1e-3)
    assert month.step_limit_kwh == 15.0
    assert month.peaks_kwh == (15.64, 15.55, 13.50)
    own = month_budget(BudgetConfig(5.0), {DAY1: 9.0, DAY2: 3.0}, DAY3, True)
    assert (own.budget_kwh, own.average_kwh, own.step_limit_kwh) == (5.0, 4.0, 5.0)
    partial = month_budget(BudgetConfig(5.0), {DAY1: 9.0}, DAY2, False)
    assert (partial.average_kwh, partial.peaks_kwh) == (None, (9.0,))


def test_B5_requirements_example_rises_to_the_top_of_the_step() -> None:
    # Static 5 kWh, a cold week puts the three-peak average at 6.1: the 5 to 10 step.
    month = month_budget(DYNAMIC, {DAY1: 6.1, DAY2: 6.1, DAY3: 6.1}, DAY4, True)
    assert month.average_kwh == pytest.approx(6.1)
    assert month.step_limit_kwh == 10.0
    assert month.budget_kwh == 10.0
    assert month.source == "own"


def test_B5_never_below_the_static_budget() -> None:
    month = month_budget(replace(DYNAMIC, hour_budget_kwh=12.0), {DAY1: 3.0}, DAY2, True)
    assert month.budget_kwh == 12.0


def test_B8_capped_so_the_month_does_not_climb_a_step() -> None:
    # Peaks 15, 3 and 3: average 7, the 5 to 10 step. Today may reach 30 - 15 - 3 = 12,
    # so the full 10 kWh limit is safe.
    peaks = {DAY1: 15.0, DAY2: 3.0, DAY3: 3.0}
    assert month_budget(DYNAMIC, peaks, DAY4, True).budget_kwh == 10.0
    # After a 10 kWh day, the next may reach only 30 - 15 - 10 = 5: average stays at 10.
    peaks[DAY4] = 10.0
    month = month_budget(DYNAMIC, peaks, "2026-01-09", True)
    assert month.budget_kwh == 5.0
    assert three_peak_average([*peaks.values(), month.budget_kwh]) <= 10.0 + 1e-9


def test_B8_todays_own_peak_does_not_limit_today() -> None:
    month = month_budget(DYNAMIC, {DAY1: 6.0, DAY2: 6.0, DAY3: 6.0, DAY4: 9.0}, DAY4, True)
    assert month.budget_kwh == 10.0  # 30 - 6 - 6 = 18, capped at the limit.


def test_B8_one_spike_early_in_the_month_does_not_raise_the_budget() -> None:
    month = month_budget(DYNAMIC, {DAY1: 15.0}, DAY2, True)
    assert month.average_kwh == 5.0
    assert month.budget_kwh == 5.0


def test_B8_part_of_the_month_unknown_stays_static() -> None:
    month = month_budget(DYNAMIC, {DAY1: 9.0, DAY2: 9.0, DAY3: 9.0}, DAY4, False)
    assert month.budget_kwh == 5.0
    assert month.source.startswith("static")


def test_B9_ceiling_caps_the_dynamic_budget() -> None:
    month = month_budget(
        replace(DYNAMIC, ceiling_kwh=8.0), {DAY1: 6.1, DAY2: 6.1, DAY3: 6.1}, DAY4, True
    )
    assert month.budget_kwh == 8.0


def test_B6_the_readers_threshold_and_peaks_take_the_place_of_its_own() -> None:
    # The real home on 2026-12-14: peaks 15.64, 13.50 and 15.55, threshold 15.
    month = month_budget(DYNAMIC, {}, DAY1, False, 15.0, (15.64, 13.50, 15.55))
    assert month.source == "meter"
    assert month.step_limit_kwh == 15.0
    assert month.budget_kwh == pytest.approx(45 - 15.64 - 15.55)


def test_B6_the_readers_threshold_with_the_addons_own_peaks() -> None:
    month = month_budget(DYNAMIC, {DAY1: 6.0, DAY2: 6.0, DAY3: 6.0}, DAY4, True, 15.0)
    assert month.step_limit_kwh == 15.0
    assert month.budget_kwh == 15.0  # 45 - 6 - 6 = 33, capped at the limit.


# ---------------------------------------------------------------- in the control step


def seeded(peaks: dict[str, float], key: str = "2026-01") -> ControlState:
    return ControlState(day_peaks=tuple(sorted(peaks.items())), month_key=key, month_complete=True)


def run(cfg: object, state: ControlState, start: datetime, minutes: float, **meter: object):  # type: ignore[no-untyped-def]
    now, result = start, None
    while now <= start + timedelta(minutes=minutes):
        r = readings(now, 2000.0, {})
        r = replace(r, meter=MeterReading(2000.0, now, None, **meter))  # type: ignore[arg-type]
        result = step(cfg, state, r)  # type: ignore[arg-type]
        state = result.state
        now += timedelta(seconds=10)
    assert result is not None
    return state, result


def test_B5_the_step_uses_the_effective_budget() -> None:
    cfg = config(5.0, budget_kwargs={"dynamic": True})
    _state, result = run(cfg, seeded({DAY1: 6.1, DAY2: 6.1, DAY3: 6.1}), at(8, 18), 1)
    assert result.status.budget_kwh == 10.0
    assert result.status.month is not None
    assert result.status.month.step_limit_kwh == 10.0


def test_B7_a_finished_hour_becomes_todays_peak() -> None:
    cfg = config(5.0, budget_kwargs={"dynamic": True})
    state, _ = run(cfg, seeded({}), at(8, 18), 61)
    assert dict(state.day_peaks)[DAY4] == pytest.approx(2.0, abs=0.01)


def test_B10_a_new_month_returns_to_the_static_budget() -> None:
    cfg = config(5.0, budget_kwargs={"dynamic": True})
    state = seeded({"2026-01-29": 9.0, "2026-01-30": 9.0, "2026-01-31": 9.0})
    state, result = run(cfg, state, at(31, 23, 58), 1)
    assert result.status.budget_kwh == 10.0
    state, result = run(cfg, state, at(1, 0, 0, month=2), 1)
    assert result.status.budget_kwh == 5.0
    assert state.month_key == "2026-02"
    assert state.month_complete  # It ran into the month.


def test_B10_the_readers_values_are_ignored_in_the_first_hour_of_a_month() -> None:
    cfg = config(5.0, budget_kwargs={"dynamic": True})
    stale = {"month_threshold_kwh": 15.0, "month_peaks_kwh": (14.0, 14.0, 14.0)}
    _state, result = run(cfg, seeded({}, "2026-02"), at(1, 0, 30, month=2), 1, **stale)
    assert result.status.budget_kwh == 5.0
    _state, result = run(cfg, seeded({}, "2026-02"), at(1, 1, 0, month=2), 1, **stale)
    assert result.status.budget_kwh == 15.0  # 45 - 14 - 14 = 17, capped at 15.


def test_B8_started_in_the_middle_of_a_month_stays_static() -> None:
    cfg = config(5.0, budget_kwargs={"dynamic": True})
    state, result = run(cfg, ControlState(), at(8, 18), 1)
    assert not state.month_complete
    assert result.status.budget_kwh == 5.0


def test_B8_a_missed_hour_makes_the_month_incomplete() -> None:
    cfg = config(5.0, budget_kwargs={"dynamic": True})
    state, _ = run(cfg, seeded({DAY1: 6.1, DAY2: 6.1, DAY3: 6.1}), at(8, 18), 1)
    state, result = run(cfg, state, at(8, 20), 1)
    assert not state.month_complete
    assert result.status.budget_kwh == 5.0


def test_N3_month_peaks_survive_a_restart() -> None:
    state = seeded({DAY1: 6.1, DAY2: 7.0})
    state.peak_hour_start, state.peak_hour_kwh = "2026-01-06T18:00:00+01:00", 3.5
    back = ControlState.from_dict(json.loads(json.dumps(state.to_dict())))
    assert back.day_peaks == state.day_peaks
    assert back.month_key == "2026-01"
    assert back.month_complete
    assert (back.peak_hour_start, back.peak_hour_kwh) == (state.peak_hour_start, 3.5)
