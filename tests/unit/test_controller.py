from __future__ import annotations

import re
from dataclasses import replace
from datetime import timedelta

import pytest

from custom_components.headroom.core import (
    ChargerReading,
    ChargerStatus,
    ControlMode,
    ControlState,
    LoadConfig,
    LoadReading,
    Notify,
    PauseCharger,
    ResumeCharger,
    SetChargerLimit,
    StepResult,
    step,
)
from custom_components.headroom.core.const import MAX_RESENDS
from custom_components.headroom.core.state import ChargerState

from .helpers import T0, TEN_S, charging, config, garage, readings, run_constant

HALF_HOUR = T0 + timedelta(minutes=30)


def _over_budget_step(state: ControlState | None = None):  # type: ignore[no-untyped-def]
    """Half an hour in, 3 kWh used, 16 kW import: projected 11 kWh against 10 (9.7 usable)."""
    return step(
        config(10.0),
        state or ControlState(),
        readings(HALF_HOUR, 16_000, {"g": charging(16)}, hour_kwh=3.0),
    )


# ---------------------------------------------------------------- reductions


def test_K3_reduction_sent_at_once_when_over_budget() -> None:
    state = ControlState(
        chargers={"g": ChargerState(last_sent_a=16, last_sent_at=HALF_HOUR - TEN_S / 2)}
    )
    result = _over_budget_step(state)
    # Allowed 13.4 kW for the rest of the hour, house 9.6 kW: 3.8 kW is 9 A on 3 phases.
    assert result.commands == (SetChargerLimit("g", 9, result.commands[0].reason, urgent=True),)


def test_N4_reason_in_plain_words() -> None:
    reason = _over_budget_step().commands[0].reason
    assert re.fullmatch(
        r"Garage reduced from 16 A to 9 A: projected 11\.0 kWh against a budget of 10\.0", reason
    )


def test_R7_every_command_carries_its_reason() -> None:
    result = _over_budget_step()
    assert result.commands
    assert all(c.reason for c in result.commands)
    assert result.state.last_reason == result.commands[-1].reason


def test_U2_reduction_with_room_waits_for_interval() -> None:
    # A car drawing less than its limit: lowering the limit is not urgent.
    state = ControlState(chargers={"g": ChargerState(last_sent_a=16, last_sent_at=T0 - TEN_S)})
    reading = charging(16, power_w=2000)
    result = step(config(5.0), state, readings(T0, 3000, {"g": reading}))
    assert result.status.headroom_kwh > 0
    assert result.commands == ()
    later = step(
        config(5.0), result.state, readings(T0 + timedelta(seconds=20), 3000, {"g": reading})
    )
    assert [c.current_a for c in later.commands if isinstance(c, SetChargerLimit)] == [9]


def test_C12_charger_paused_when_less_than_minimum_is_available() -> None:
    # 4.7 kWh usable, 4.5 kW house: 200 W is less than 6 A.
    result = step(config(5.0), ControlState(), readings(T0, 4500 + 6368, {"g": charging(16)}))
    assert [type(c) for c in result.commands] == [PauseCharger]
    assert "Garage paused: 6 A does not fit" in result.commands[0].reason
    assert result.state.chargers["g"].paused_by_us


def test_C12_pause_without_budget_pressure_waits_for_interval() -> None:
    state = ControlState(chargers={"g": ChargerState(last_sent_a=8, last_sent_at=T0 - TEN_S)})
    # Car draws nothing, so the projection is fine, but only 2 A fit.
    result = step(
        config(5.0),
        state,
        readings(T0, 4000, {"g": charging(8, power_w=0, status=ChargerStatus.CONNECTED)}),
    )
    assert result.commands == ()


# ---------------------------------------------------------------- increases


def test_K4_increase_needs_room_for_60_seconds() -> None:
    _, sent, _ = run_constant(
        config(10.0), T0, timedelta(minutes=2), 1000 + 8 * 398, {"g": charging(8)}
    )
    raises = [(t, c) for t, c in sent if isinstance(c, SetChargerLimit)]
    assert raises[0][0] == T0 + timedelta(seconds=60)
    assert raises[0][1].current_a == 16
    assert raises[0][1].reason.startswith("Garage raised from 8 A to 16 A")


def test_K4_increase_goes_to_lowest_target_seen_during_hold() -> None:
    cfg = config(10.0)
    state = ControlState()
    for i in range(7):
        house = 6000 if i == 3 else 1000  # A short peak in the middle of the hold.
        now = T0 + TEN_S * i
        result = step(cfg, state, readings(now, house + 8 * 398, {"g": charging(8)}))
        state = result.state
    raises = [c for c in result.commands if isinstance(c, SetChargerLimit)]
    assert raises
    assert raises[0].current_a < 16


def test_K4_room_must_last_without_a_break() -> None:
    cfg = config(10.0)
    state = ControlState()
    for i in range(6):  # 50 s of room, then none.
        state = step(cfg, state, readings(T0 + TEN_S * i, 4184, {"g": charging(8)})).state
    state = step(cfg, state, readings(T0 + TEN_S * 6, 9000, {"g": charging(8)})).state
    assert state.chargers["g"].raise_since is None


def test_K5_no_raise_in_last_five_minutes() -> None:
    start = T0 + timedelta(minutes=54)
    _, sent, _ = run_constant(
        config(10.0), start, timedelta(minutes=7), 1000 + 8 * 398, {"g": charging(8)}, hour_kwh=None
    )
    raises = [t for t, c in sent if isinstance(c, SetChargerLimit) and c.current_a > 8]
    assert raises
    assert all(t.minute < 55 or t.minute >= 60 or t.hour == 19 for t in raises)
    in_tail = [t for t in raises if t.hour == 18 and t.minute >= 55]
    assert in_tail == []


def test_K5_raise_waits_for_next_hour() -> None:
    start = T0 + timedelta(minutes=56)
    _, sent, _ = run_constant(
        config(10.0), start, timedelta(minutes=5), 1000 + 8 * 398, {"g": charging(8)}
    )
    assert [t for t, _ in sent] == [T0 + timedelta(hours=1)]


# ---------------------------------------------------------------- pause and resume


def test_C17_paused_charger_stays_paused_five_minutes() -> None:
    cfg = config(5.0)
    paused = ControlState(
        chargers={"g": ChargerState(paused_by_us=True, paused_at=T0, last_sent_at=T0)}
    )
    reading = charging(16, power_w=0, status=ChargerStatus.PAUSED)
    _, sent, _ = run_constant(
        cfg, T0 + TEN_S, timedelta(minutes=6), 1000, {"g": reading}, state=paused
    )
    resumes = [t for t, c in sent if isinstance(c, ResumeCharger)]
    assert resumes == [T0 + timedelta(minutes=5)]


def limits_sent(result: StepResult) -> list[int]:
    return [c.current_a for c in result.commands if isinstance(c, SetChargerLimit)]


def test_C5_the_limit_goes_straight_after_the_resume() -> None:
    # Easee resumes by setting the dynamic limit to 32 A. A limit sent before the resume is
    # overwritten; one sent straight after it holds (probe 0.0.6).
    cfg = config(5.0)
    paused = ControlState(
        chargers={"g": ChargerState(paused_by_us=True, paused_at=T0 - timedelta(minutes=10))}
    )
    reading = charging(0, power_w=0, status=ChargerStatus.PAUSED)
    state, sent, _ = run_constant(cfg, T0, timedelta(minutes=2), 1000, {"g": reading}, paused)
    commands = [c for _, c in sent]
    assert [type(c) for c in commands] == [ResumeCharger, SetChargerLimit]
    assert commands[1].current_a == 9  # (4.7 kW - 1 kW house) / 398 W
    assert commands[1].urgent
    assert commands[1].reason == "Garage set to 9 A after resuming, which it does at 32 A"
    at = T0 + timedelta(minutes=2)
    held = step(cfg, state, readings(at, 1000 + 9 * 398, {"g": charging(9)}))
    assert limits_sent(held) == []
    assert not held.state.chargers["g"].limit_follows


def test_C5_if_the_charger_still_reports_32_A_the_limit_goes_again_at_once() -> None:
    cfg = config(5.0)
    paused = ControlState(
        chargers={"g": ChargerState(paused_by_us=True, paused_at=T0 - timedelta(minutes=10))}
    )
    reading = charging(0, power_w=0, status=ChargerStatus.PAUSED)
    state, _, _ = run_constant(cfg, T0, timedelta(minutes=2), 1000, {"g": reading}, paused)
    at = T0 + timedelta(minutes=2, seconds=10)
    again = step(cfg, state, readings(at, 1000 + 16 * 398, {"g": charging(32, 16 * 398)}))
    assert limits_sent(again) == [9]
    assert all(c.urgent for c in again.commands if isinstance(c, SetChargerLimit))


def test_C17_no_resume_while_less_than_minimum_fits() -> None:
    cfg = config(5.0)
    paused = ControlState(
        chargers={"g": ChargerState(paused_by_us=True, paused_at=T0 - timedelta(minutes=10))}
    )
    reading = charging(16, power_w=0, status=ChargerStatus.PAUSED)
    _, sent, _ = run_constant(cfg, T0, timedelta(minutes=2), 4500, {"g": reading}, state=paused)
    assert sent == []


def test_C5_resumed_by_someone_else_is_treated_as_running() -> None:
    state = ControlState(chargers={"g": ChargerState(paused_by_us=True, paused_at=T0)})
    result = step(config(10.0), state, readings(T0, 5000, {"g": charging(16)}))
    assert not result.state.chargers["g"].paused_by_us


# ---------------------------------------------------------------- shares


def test_C13_higher_priority_gets_headroom_first() -> None:
    cfg = config(10.0, [garage(priority=1), replace(garage(), id="d", name="Drive", priority=2)])
    # 9.7 kW allowed, 1 kW house: 8.7 kW for both. Drive keeps its 6 A minimum (2.4 kW),
    # since the control order reduces every charger to its minimum before pausing any;
    # Garage gets the rest: 15 A (6.0 kW).
    chargers = {"g": charging(None, power_w=0), "d": charging(None, power_w=0)}
    result = step(cfg, ControlState(), readings(T0, 1000, chargers))
    sent = {c.charger_id: c for c in result.commands}
    assert isinstance(sent["g"], SetChargerLimit)
    assert sent["g"].current_a == 15
    assert isinstance(sent["d"], SetChargerLimit)
    assert sent["d"].current_a == 6


def test_C13_lower_priority_pauses_when_both_minimums_do_not_fit() -> None:
    cfg = config(10.0, [garage(priority=1), replace(garage(), id="d", name="Drive", priority=2)])
    # 9.7 kW allowed, 6 kW house: 3.7 kW fits one 6 A minimum (2.4 kW), not two.
    chargers = {"g": charging(None, power_w=0), "d": charging(None, power_w=0)}
    result = step(cfg, ControlState(), readings(T0, 6000, chargers))
    sent = {c.charger_id: c for c in result.commands}
    assert isinstance(sent["g"], SetChargerLimit)
    assert sent["g"].current_a == 9
    assert isinstance(sent["d"], PauseCharger)


@pytest.mark.parametrize(
    "status", [ChargerStatus.DISCONNECTED, ChargerStatus.DONE, ChargerStatus.PAUSED]
)
def test_C16_charger_without_a_car_drawing_gets_no_share(status: ChargerStatus) -> None:
    state = ControlState(
        chargers={"g": ChargerState(paused_by_us=status is ChargerStatus.DISCONNECTED)}
    )
    result = step(
        config(5.0), state, readings(T0, 9000, {"g": charging(16, power_w=0, status=status)})
    )
    assert [c for c in result.commands if not isinstance(c, Notify)] == []
    assert not result.state.chargers["g"].paused_by_us


def test_K7_charger_that_stops_answering_counts_as_house_load() -> None:
    reading = charging(16, power_w=6368, online=False)
    result = step(config(10.0), ControlState(), readings(T0, 8000, {"g": reading}))
    assert result.commands == ()
    assert result.status.house_w == 8000


def test_missing_charger_reading_is_skipped() -> None:
    result = step(config(10.0), ControlState(), readings(T0, 8000, {}))
    assert result.commands == ()


# ---------------------------------------------------------------- energy this hour


def test_M3_hour_import_built_from_power_without_hour_entity() -> None:
    _, _, result = run_constant(config(10.0), T0, timedelta(minutes=30), 3600, {})
    assert result.status.energy_kwh == pytest.approx(1.8)
    assert result.status.projected_kwh == pytest.approx(3.6)


def test_M2_meter_hour_import_is_used_when_given() -> None:
    result = step(config(10.0), ControlState(), readings(HALF_HOUR, 2000, {}, hour_kwh=2.5))
    assert result.status.energy_kwh == pytest.approx(2.5)


def test_M2_a_lifetime_total_is_never_taken_for_the_hour_counter() -> None:
    """The real home, 2026-12-15: Accumulated active import (117,566 kWh) was picked."""
    state = ControlState()
    for i in range(3):
        result = step(
            config(10.0), state, readings(HALF_HOUR + TEN_S * i, 3600, {}, hour_kwh=117566.38)
        )
        state = result.state
    assert not state.meter_hour_trusted
    assert result.status.energy_kwh == pytest.approx(0.02)  # From power: 3.6 kW for 20 s.


def test_M2_hour_import_is_brought_up_to_date_with_power() -> None:
    result = step(
        config(10.0),
        ControlState(),
        readings(HALF_HOUR, 3600, {}, hour_kwh=2.5, meter_at=HALF_HOUR - TEN_S),
    )
    assert result.status.energy_kwh == pytest.approx(2.51)


def test_M6_meter_clock_behind_does_not_carry_last_hour_into_the_new_one() -> None:
    cfg = config(10.0)
    state, _, _ = run_constant(
        cfg, T0 + timedelta(minutes=59), timedelta(seconds=50), 3600, {}, hour_kwh=4.5
    )
    boundary = T0 + timedelta(hours=1)
    stale = step(cfg, state, readings(boundary, 3600, {}, hour_kwh=4.6))
    assert stale.status.energy_kwh < 0.05
    fresh = step(cfg, stale.state, readings(boundary + TEN_S, 3600, {}, hour_kwh=0.01))
    assert fresh.status.energy_kwh == pytest.approx(0.01)
    assert fresh.state.meter_hour_trusted


def _through_boundary(cfg, hour_values):  # type: ignore[no-untyped-def]
    """Run the last minute of an hour at 3.6 kW, then feed the meter hour values given,
    one per 10 s step from the boundary. Returns the step results after the boundary."""
    state, _, _ = run_constant(
        cfg, T0 + timedelta(minutes=59), timedelta(seconds=50), 3600, {}, hour_kwh=3.5
    )
    results = []
    for i, value in enumerate(hour_values):
        result = step(
            cfg, state, readings(T0 + timedelta(hours=1) + TEN_S * i, 3600, {}, hour_kwh=value)
        )
        state = result.state
        results.append(result)
    return results


def test_M6_late_meter_reset_waits_for_the_reset() -> None:
    # The counter keeps showing the last hour for 80 s, longer than any fixed grace period.
    stale = [3.5 + 0.01 * i for i in range(9)]
    results = _through_boundary(config(10.0), [*stale, 0.0])
    assert all(r.status.energy_kwh < 0.1 for r in results)
    assert not results[-2].state.meter_hour_trusted
    assert results[-1].state.meter_hour_trusted


def test_M6_energy_before_a_late_reset_is_kept() -> None:
    # Reset after 40 s: the counter starts again from 0, but 40 s at 3.6 kW (0.04 kWh) were
    # already used in this hour.
    results = _through_boundary(config(10.0), [3.5, 3.51, 3.52, 3.53, 0.0, 0.01])
    assert results[4].state.meter_hour_offset_kwh == pytest.approx(0.04)
    assert results[4].status.energy_kwh == pytest.approx(0.04)
    assert results[5].status.energy_kwh == pytest.approx(0.05)


def test_M6_hour_total_includes_energy_before_the_reset() -> None:
    cfg = config(10.0)
    results = _through_boundary(cfg, [3.5, 3.51, 0.0])
    state = results[-1].state
    now = T0 + timedelta(hours=1) + TEN_S * 2
    while now < T0 + timedelta(hours=2):
        now += TEN_S
        value = 3.6 * (now - (T0 + timedelta(hours=1, seconds=20))).total_seconds() / 3600
        state = step(cfg, state, readings(now, 3600, {}, hour_kwh=round(value, 4))).state
    assert state.hourly_totals[-1][1] == pytest.approx(3.6, abs=0.02)


def test_M6_restart_across_the_boundary_trusts_the_meter_after_grace() -> None:
    cfg = config(10.0)
    state, _, _ = run_constant(
        cfg, T0 + timedelta(minutes=50), timedelta(minutes=5), 3600, {}, hour_kwh=3.0
    )
    later = T0 + timedelta(hours=1, minutes=10)
    result = step(cfg, state, readings(later, 3600, {}, hour_kwh=0.6))
    assert not result.state.window_from_rollover
    assert result.state.meter_hour_trusted
    assert result.status.energy_kwh == pytest.approx(0.6)


def test_M6_reset_after_trusting_keeps_what_was_counted() -> None:
    cfg = config(10.0)
    boundary = T0 + timedelta(hours=1)
    state = ControlState()
    for i, value in enumerate([0.0, 0.03, 0.06, 0.08, 0.0, 0.01]):
        result = step(cfg, state, readings(boundary + TEN_S * i, 3600, {}, hour_kwh=value))
        state = result.state
    assert state.meter_hour_offset_kwh == pytest.approx(0.08)
    assert result.status.energy_kwh == pytest.approx(0.09)


def test_M6_a_counter_stepping_back_mid_hour_is_a_glitch_not_a_reset() -> None:
    """The real home, 2026-12-15 at 22:51: the reader dropped out and its hour counter went
    from 7.91 to 7.88 kWh, then 8.00. Taken as a reset, the hour showed 15.9 kWh."""
    cfg = config(10.0)
    start = T0 + timedelta(minutes=51)
    state = ControlState()
    for i, value in enumerate([7.85, 7.88, 7.91, 7.88, 8.0]):
        result = step(cfg, state, readings(start + TEN_S * i, 3600, {}, hour_kwh=value))
        state = result.state
        assert result.status.energy_kwh < 8.1
    assert state.meter_hour_offset_kwh == 0.0
    assert result.status.energy_kwh == pytest.approx(8.0)


def test_M6_meter_hour_trusted_after_grace_period() -> None:
    cfg = config(10.0)
    result = step(cfg, ControlState(), readings(T0 + timedelta(minutes=20), 3600, {}, hour_kwh=1.2))
    assert result.state.meter_hour_trusted


def test_B6_hourly_totals_are_stored_at_rollover() -> None:
    cfg = config(10.0)
    state, _, _ = run_constant(cfg, T0, timedelta(minutes=59, seconds=50), 3600, {})
    result = step(cfg, state, readings(T0 + timedelta(hours=1), 3600, {}))
    start, total = result.state.hourly_totals[-1]
    assert start == T0
    assert total == pytest.approx(3.6)
    assert result.state.integrated_kwh == pytest.approx(0)


def test_B6_hourly_total_prefers_the_meter() -> None:
    cfg = config(10.0)
    state, _, _ = run_constant(
        cfg, T0 + timedelta(minutes=30), timedelta(minutes=29), 3600, {}, hour_kwh=3.3
    )
    result = step(cfg, state, readings(T0 + timedelta(hours=1), 3600, {}, hour_kwh=0.0))
    assert result.state.hourly_totals[-1] == (T0, 3.3)


def test_N3_restart_jump_forward_starts_a_fresh_window() -> None:
    cfg = config(10.0)
    state, _, _ = run_constant(cfg, T0, timedelta(minutes=10), 3600, {})
    result = step(cfg, state, readings(T0 + timedelta(hours=5, minutes=5), 3600, {}))
    # The rest of the old hour is filled in at the last known power, which errs on the
    # high side; the hours in between are unknown and not stored.
    assert result.state.hourly_totals == ((T0, pytest.approx(3.6)),)
    assert result.status.energy_kwh == pytest.approx(0.3)


# ---------------------------------------------------------------- safe mode and purity


def test_M5_K6_meter_lost_after_120_seconds_drops_charger_to_minimum() -> None:
    cfg = config(10.0)
    fresh = step(
        cfg,
        ControlState(),
        readings(T0, 5000, {"g": charging(16)}, meter_at=T0 - timedelta(seconds=120)),
    )
    assert not fresh.status.safe_mode
    lost = step(
        cfg,
        ControlState(),
        readings(T0, 5000, {"g": charging(16)}, meter_at=T0 - timedelta(seconds=121)),
    )
    assert lost.status.safe_mode
    assert lost.commands == (SetChargerLimit("g", 6, lost.commands[0].reason, urgent=True),)
    assert "meter lost" in lost.commands[0].reason


def test_K6_safe_mode_without_any_meter_value() -> None:
    result = step(config(10.0), ControlState(), readings(T0, None, {"g": charging(6)}))
    assert result.status.safe_mode
    assert result.commands == ()


def test_K6_a_short_dropout_is_held_like_silence() -> None:
    """The real home, 2026-12-15: the reader's power went unavailable for about 20 s every few
    hours, and each time Headroom dropped both chargers to 6 A at once. On 2026-12-16 its link
    dropped out for 60 to 90 s several times a night, so the limit went from 60 s to 120 s."""
    cfg = config(10.0)
    state, _, _ = run_constant(cfg, HALF_HOUR, timedelta(minutes=2), 6000, {"g": charging(16)})
    last_value = HALF_HOUR + timedelta(minutes=2)
    for i in range(1, 12):  # 110 s with no usable value.
        result = step(cfg, state, readings(last_value + TEN_S * i, None, {"g": charging(16)}))
        state = result.state
        assert not result.status.safe_mode
        assert result.commands == ()
    # Two minutes after the last value, it is lost.
    result = step(cfg, state, readings(last_value + TEN_S * 13, None, {"g": charging(16)}))
    assert result.status.safe_mode
    assert any("meter lost" in getattr(c, "reason", "") for c in result.commands)


def test_K6_a_held_reading_does_not_carry_its_hour_counter_into_the_next_hour() -> None:
    """The meter goes silent at 17:59:50 with 7.6 kWh in its hour counter. Held into the next
    hour, that counter is the last hour's and must not count as this one's (M6)."""
    cfg = config(8.0)
    last = T0 + timedelta(minutes=59, seconds=50)
    state, _, _ = run_constant(
        cfg,
        T0 + timedelta(minutes=58),
        timedelta(minutes=1, seconds=50),
        7000,
        {"g": charging(16)},
        hour_kwh=7.6,
    )
    for i in range(1, 11):  # 100 s into the next hour, no meter value.
        result = step(cfg, state, readings(last + TEN_S * i, None, {"g": charging(16)}))
        state = result.state
        assert result.status.energy_kwh < 0.3
        assert not [c for c in result.commands if isinstance(c, PauseCharger)]


def test_K6_safe_mode_leaves_paused_charger_paused() -> None:
    state = ControlState(chargers={"g": ChargerState(paused_by_us=True, paused_at=T0)})
    result = step(
        config(10.0), state, readings(T0, None, {"g": charging(16, 0, ChargerStatus.PAUSED)})
    )
    assert result.commands == ()


def test_U4_gives_up_after_three_resends() -> None:
    state = ControlState(
        chargers={
            "g": ChargerState(
                last_sent_a=9, resends=MAX_RESENDS, last_sent_at=HALF_HOUR - timedelta(minutes=1)
            )
        }
    )
    commands = _over_budget_step(state).commands
    assert not [c for c in commands if isinstance(c, SetChargerLimit)]


def test_O11_notifies_once_when_another_service_keeps_changing_the_limit() -> None:
    state = ControlState(
        chargers={
            "g": ChargerState(
                last_sent_a=9, resends=MAX_RESENDS, last_sent_at=HALF_HOUR - timedelta(minutes=1)
            )
        }
    )
    first = _over_budget_step(state)
    (notice,) = first.commands
    assert isinstance(notice, Notify)
    assert notice.reason.startswith("Another service keeps changing the limit of Garage")
    assert _over_budget_step(first.state).commands == ()


def test_U4_resend_after_readback_wait_is_counted() -> None:
    state = ControlState(
        chargers={"g": ChargerState(last_sent_a=9, last_sent_at=HALF_HOUR - timedelta(minutes=1))}
    )
    result = _over_budget_step(state)
    assert result.state.chargers["g"].resends == 1


def test_R4_step_does_not_change_the_state_passed_in() -> None:
    state = ControlState()
    before = state.to_dict()
    _over_budget_step(state)
    assert state.to_dict() == before


def test_R6_same_inputs_give_same_commands() -> None:
    first = _over_budget_step()
    second = _over_budget_step()
    assert first.commands == second.commands
    assert first.state.to_dict() == second.state.to_dict()


def test_O1_control_mode_is_a_setting_per_charger() -> None:
    cfg = config(chargers=[garage(control_mode=ControlMode.LIMITS_ONLY)])
    assert cfg.chargers[0].control_mode is ControlMode.LIMITS_ONLY
    assert garage().control_mode is ControlMode.FULL


def test_C1_charger_ids_are_unique() -> None:
    with pytest.raises(ValueError, match="unique"):
        config(chargers=[garage(), garage()])
    with pytest.raises(KeyError):
        config().charger("missing")


def test_unused_reading_type_is_plain_data() -> None:
    assert ChargerReading(ChargerStatus.CHARGING).power_w == 0.0


def test_O11_the_addons_own_pauses_and_resumes_are_not_counted() -> None:
    # A pause sets the limit to 0 A and a resume to 32 A (probe, 0.0.4).
    cfg = config(10.0)
    state = ControlState(
        chargers={"g": ChargerState(last_sent_a=9, last_sent_at=T0 - timedelta(minutes=5))}
    )
    now = T0
    for _ in range(4):
        state.chargers["g"].paused_by_us = False
        state = step(cfg, state, readings(now, 1500 + 9 * 398, {"g": charging(9)})).state
        state.chargers["g"].paused_by_us, state.chargers["g"].paused_at = True, now
        paused = charging(0, 0.0, ChargerStatus.CONNECTED)
        result = step(cfg, state, readings(now + TEN_S, 9000, {"g": paused}))
        state = result.state
        assert not [c for c in result.commands if isinstance(c, Notify)]
        state.chargers["g"].paused_by_us = False
        resumed = charging(32, 9 * 398.0)
        result = step(cfg, state, readings(now + 2 * TEN_S, 1500 + 9 * 398, {"g": resumed}))
        state = result.state
        assert not [c for c in result.commands if isinstance(c, Notify)]
        now += timedelta(minutes=10)


def test_U4_after_a_resume_the_same_limit_again_is_not_a_resend() -> None:
    # Each pause sets 0 A and each resume 32 A, so 9 A after every resume is new each time.
    # Counted as resends, the addon gave up after three and left the charger at 32 A.
    cfg = config(5.0)
    paused = ControlState(
        chargers={
            "g": ChargerState(
                last_sent_a=9,
                resends=MAX_RESENDS,
                paused_by_us=True,
                paused_at=T0 - timedelta(minutes=10),
            )
        }
    )
    reading = charging(0, power_w=0, status=ChargerStatus.PAUSED)
    _, sent, _ = run_constant(cfg, T0, timedelta(minutes=2), 1000, {"g": reading}, paused)
    commands = [c for _, c in sent]
    assert [type(c) for c in commands] == [ResumeCharger, SetChargerLimit]
    assert commands[1].current_a == 9


def test_K2_house_load_pairs_the_meter_with_what_was_drawn_when_it_was_read() -> None:
    """The real home, 22:00 on 2026-12-17: another service stopped the car, and the charger
    read 0 W six seconds before the meter, which reports every 10 s, dropped. For one step the
    car's 7 kW counted as house load, and Venstre was paused: "6 A does not fit"."""
    cfg = config(10.0)
    read_at = T0 + timedelta(seconds=1)  # 18:00:01, the first seconds of the hour.
    first = step(cfg, ControlState(), readings(read_at, 8700, {"g": charging(16, 7000)}))
    assert first.status.house_w == pytest.approx(1700)
    stopped = ChargerReading(status=ChargerStatus.CONNECTED, power_w=0.0, reported_limit_a=16)
    # 18:00:09: the same meter sample, but the charger already reads 0 W.
    later = step(
        cfg,
        first.state,
        readings(T0 + 9 * timedelta(seconds=1), 8700, {"g": stopped}, meter_at=read_at),
    )
    assert later.status.house_w == pytest.approx(1700)  # Not 8700.
    assert not [c for c in later.commands if isinstance(c, PauseCharger)]
    # The next sample shows the car gone, and is set against the charger's 0 W.
    fresh = step(cfg, later.state, readings(T0 + 11 * timedelta(seconds=1), 1700, {"g": stopped}))
    assert fresh.status.house_w == pytest.approx(1700)


def test_K2_a_meter_sample_from_before_the_charger_changed_is_set_against_the_old_draw() -> None:
    """The real home, 20:37 on 2026-12-18, on 0.6.1: Tibber stopped the car, and its charger
    read 0 W at 20:37:20. The step at 20:37:21 first saw the meter's 20:37:12 sample, which
    still had the car in it: set against the charger's 0 W, the car's 9 kW looked like house
    load, and Venstre was paused: "6 A does not fit". The entities' own times tell which
    came first."""
    cfg = config(10.0)
    at = T0 + timedelta(minutes=37)
    second = timedelta(seconds=1)
    stopped = ChargerReading(
        status=ChargerStatus.CONNECTED,
        power_w=0.0,
        reported_limit_a=4,
        power_changed_at=at + 20 * second,
    )
    state = ControlState()
    seen = []
    for step_s, meter_w, meter_s, charger in (
        (11, 12636, 2, charging(13, 9133)),
        (21, 12636, 12, stopped),  # The sample is from before the charger read 0 W.
        (31, 7518, 22, stopped),  # From after: half way down.
        (41, 3275, 32, stopped),
    ):
        result = step(
            cfg,
            state,
            readings(
                at + step_s * second,
                meter_w,
                {"g": charger},
                hour_kwh=4.0,
                meter_at=at + meter_s * second,
            ),
        )
        state = result.state
        assert not [c for c in result.commands if isinstance(c, PauseCharger)], step_s
        seen.append(round(result.status.house_w))
    assert seen == [3503, 3503, 7518, 3275]


def test_K2_a_load_that_switched_itself_off_after_the_meter_sample_is_not_house_load() -> None:
    """A water heater's own thermostat turns it off between the meter's sample and the step;
    a draw that changed before the sample is set against it as it is now."""
    heater = LoadConfig("h", "Water heater", 2000)
    cfg = config(10.0, loads=(heater,))
    on = {"h": LoadReading(True, 2000.0)}
    first = step(cfg, ControlState(), replace(readings(HALF_HOUR, 5000), loads=on))
    assert first.status.house_w == pytest.approx(3000)
    off_late = {"h": LoadReading(False, 0.0, power_changed_at=HALF_HOUR + 8 * timedelta(seconds=1))}
    later = step(
        cfg,
        first.state,
        replace(
            readings(HALF_HOUR + TEN_S, 5000, meter_at=HALF_HOUR + 5 * timedelta(seconds=1)),
            loads=off_late,
        ),
    )
    assert later.status.house_w == pytest.approx(3000)  # Not 5000.
    off_early = {
        "h": LoadReading(False, 0.0, power_changed_at=HALF_HOUR + 2 * timedelta(seconds=1))
    }
    early = step(
        cfg,
        first.state,
        replace(
            readings(HALF_HOUR + TEN_S, 3000, meter_at=HALF_HOUR + 5 * timedelta(seconds=1)),
            loads=off_early,
        ),
    )
    assert early.status.house_w == pytest.approx(3000)  # The sample already shows it off.


def test_K2_a_car_that_starts_before_the_meter_shows_it_is_not_taken_off_the_house() -> None:
    cfg = config(10.0)
    waiting = ChargerReading(status=ChargerStatus.CONNECTED, power_w=0.0, reported_limit_a=16)
    first = step(cfg, ControlState(), readings(HALF_HOUR, 3000, {"g": waiting}))
    started = step(
        cfg, first.state, readings(HALF_HOUR + TEN_S, 3000, {"g": charging(16)}, meter_at=HALF_HOUR)
    )
    assert started.status.house_w == pytest.approx(3000)  # Not 3000 less the car's 6.4 kW.
