"""tools/dryrun_report.py: the hour figures and the report, from made-up history."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from tools.dryrun_report import (
    History,
    actions,
    energy_kwh,
    hour_counter_total,
    hours,
    parse_series,
    power_scale,
    report,
    rows,
    state_seconds,
)

OSLO = ZoneInfo("Europe/Oslo")
T0 = datetime(2026, 12, 14, 17, 0, tzinfo=OSLO)


def state(minutes: float, value: Any, **attributes: Any) -> dict[str, Any]:
    at = (T0 + timedelta(minutes=minutes)).isoformat()
    return {"state": str(value), "last_changed": at, "attributes": attributes}


def test_power_is_added_up_per_hour_with_gaps_left_out() -> None:
    states = [state(0, 6.0, unit_of_measurement="kW"), state(30, "unavailable"), state(45, 12.0)]
    series = parse_series(states, power_scale(states))
    # 6 kW held 15 of its 30 minutes, then 12 kW for the last 15.
    assert energy_kwh(series, T0, T0 + timedelta(hours=1)) == 1.5 + 3.0
    assert energy_kwh(series, T0 + timedelta(minutes=30), T0 + timedelta(minutes=45)) is None


def test_a_value_is_held_at_most_15_minutes() -> None:
    series = parse_series([state(0, 4000)])
    assert energy_kwh(series, T0, T0 + timedelta(hours=1)) == 1.0  # 4 kW for 15 min


def test_hours_follow_the_local_clock_across_a_dst_change() -> None:
    start = datetime(2026, 10, 25, 1, 0, tzinfo=OSLO)
    end = (start.astimezone(UTC) + timedelta(hours=4)).astimezone(OSLO)  # 4 real hours
    found = hours(start, end, OSLO)
    assert len(found) == 4  # 02:00 comes twice that night
    assert [h.strftime("%H") for h in found] == ["01", "02", "02", "03"]


def test_actions_are_taken_once_from_the_repeating_log_attribute() -> None:
    a = {"at": T0.isoformat(), "reason": "Garage reduced from 16 A to 10 A: x", "sent": False}
    b = {"at": (T0 + timedelta(minutes=5)).isoformat(), "reason": "Heater shed: y", "sent": False}
    log = actions([state(0, "a", log=[a]), state(5, "b", log=[b, a])])
    assert log == [a, b]


def test_status_time_is_counted_per_state() -> None:
    spent = state_seconds([state(0, "normal"), state(40, "limiting")], T0, T0 + timedelta(hours=1))
    assert spent == {"normal": 2400, "limiting": 1200}


def _history(**overrides: Any) -> History:
    reduce = {
        "at": (T0 + timedelta(minutes=20)).isoformat(),
        "reason": "Garage reduced from 16 A to 10 A: projected 5.3 kWh against a budget of 5.0",
        "sent": False,
        "error": None,
    }
    values: dict[str, Any] = {
        "tz": OSLO,
        "start": T0,
        "end": T0 + timedelta(hours=2),
        "dry_run": True,
        "meter": parse_series(
            [
                state(0, 6000),
                state(15, 6000),
                state(30, 6000),
                state(45, 6000),
                state(60, 3000),
                state(75, 3000),
                state(90, 3000),
                state(105, 3000),
            ]
        ),
        "meter_hour": [],
        "headroom_hour": parse_series([state(59, 5.9), state(119, 3.0)]),
        "budget": parse_series([state(0, 5.0)]),
        "chargers": {
            "Garage": parse_series(
                [state(0, 2400), state(15, 2400), state(30, 2400), state(45, 2400), state(60, 0)]
            )
        },
        "status": [state(0, "normal"), state(20, "limiting"), state(60, "normal")],
        "last_action": [state(20, reduce["reason"], log=[reduce])],
    }
    return History(**(values | overrides))


def test_an_hour_over_the_budget_and_its_action() -> None:
    first, second = rows(_history())
    assert first.measured_kwh == 6.0 and first.budget_kwh == 5.0 and first.over
    assert first.charger_kwh == {"Garage": 2.4}
    assert len(first.actions) == 1
    assert second.measured_kwh == 3.0 and not second.over and not second.actions


def test_the_meters_own_hour_counter_wins_over_the_added_up_power() -> None:
    (first, _) = rows(
        _history(meter_hour=parse_series([state(10, 1.0), state(59, 4.8), state(61, 0.1)]))
    )
    assert first.measured_kwh == 4.8 and not first.over


def test_the_meters_counter_is_read_between_its_resets() -> None:
    """The real home's reader resets about 42 s after the hour, so the hour's first seconds
    still show the previous hour's total: 3.05 kWh then, where this hour came to 2.27."""
    s = 1 / 60
    series = parse_series(
        [
            *(state(0, 3.04), state(20 * s, 3.05), state(42 * s, 0.01), state(30, 1.1)),
            *(state(59.9, 2.26), state(60 + 4 * s, 2.27), state(60 + 42 * s, 0.01)),
        ]
    )
    assert hour_counter_total(series, T0, T0 + timedelta(hours=1)) == 2.27
    late_start = parse_series([state(1, 0.02), state(59, 1.9), state(61, 0.0)])
    assert hour_counter_total(late_start, T0, T0 + timedelta(hours=1)) == 1.9
    assert hour_counter_total(parse_series([]), T0, T0 + timedelta(hours=1)) is None


def test_the_report_reads_as_a_summary_a_table_and_the_actions() -> None:
    text = report(_history())
    assert "Dry run is on." in text
    assert "- Hours over the budget: 1 (Mon 17:00)." in text
    assert "- Over the budget with an action logged that hour: 1 of 1." in text
    assert "off by 0.05 kWh on average, 0.10 at most." in text  # 5.9 against 6.0, 3.0 against 3.0
    assert "| Mon 14 17:00 | 6.00 | 5.90 | 5.00 | **over** | 2.40 | limiting 40 min | 1 |" in text
    reason = "Garage reduced from 16 A to 10 A: projected 5.3 kWh against a budget of 5.0"
    assert f"- 17:20:00 {reason} (not sent)" in text
    assert "- Garage reduced from 16 A to 10 A: 1" in text
