"""Level 2: scenario files run against the simulated house (docs/Simulation.md)."""

from __future__ import annotations

from pathlib import Path

import pytest

from custom_components.headroom.core import PauseCharger
from simulator.runner import RunResult, run_scenario
from simulator.scenario import load_scenario

SCENARIOS = Path(__file__).resolve().parents[2] / "scenarios"
OUTPUT = Path(__file__).resolve().parents[2] / "sim-output"


def _run(name: str) -> RunResult:
    result = run_scenario(load_scenario(SCENARIOS / f"{name}.yaml"), OUTPUT)
    assert result.ok, "\n".join([*result.failures, f"timeline: {result.timeline}"])
    return result


@pytest.mark.parametrize("path", sorted(SCENARIOS.glob("*.yaml")), ids=lambda p: p.stem)
def test_every_scenario_passes(path: Path) -> None:
    result = run_scenario(load_scenario(path), OUTPUT)
    assert result.ok, "\n".join([*result.failures, f"timeline: {result.timeline}"])


def test_C3_S9_quiet_night_car_ready_under_budget() -> None:
    result = _run("quiet_night")
    assert result.figures.deadlines_met == {"garage": True}
    assert result.figures.hours_over_budget == 0


def test_K1_K3_N2_cooking_peak_reduces_within_15_seconds() -> None:
    result = _run("cooking_peak")
    first = next(
        s for s in result.recorder.sent if s.reduction and s.time.hour == 17 and s.time.minute >= 30
    )
    assert (first.time - result.scenario.events[0].start).total_seconds() <= 15


def test_U1_nothing_changes_sends_nothing() -> None:
    result = _run("nothing_changes")
    assert result.figures.updates_per_charger == {"garage": 1}


def test_K4_K5_last_minutes_no_increase() -> None:
    _run("last_minutes")


def test_C4_max_limit_actions_never_called_in_any_scenario() -> None:
    for path in SCENARIOS.glob("*.yaml"):
        result = run_scenario(load_scenario(path))
        assert result.ok
    # The simulated charger raises on the two forbidden actions, which fails the run.


def test_N6_runs_with_four_chargers() -> None:
    from simulator.scenario import scenario_from_dict

    scenario = scenario_from_dict(
        {
            "name": "four chargers",
            "start": "2026-01-15T17:00:00",
            "duration_hours": 3,
            "hour_budget_kwh": 15,
            "chargers": [
                {"name": f"charger {i}", "car": {"capacity_kwh": 60, "charge": 30}}
                for i in range(4)
            ],
            "events": [{"at": "17:30", "house_load_w": 5000, "for_minutes": 30}],
            "expect": {"hours_over_budget": 0},
        }
    )
    result = run_scenario(scenario, OUTPUT)
    assert result.ok, result.failures


def test_M3_M6_late_hour_reset_causes_no_pause() -> None:
    result = _run("late_hour_reset")
    assert not any(isinstance(s.command, PauseCharger) for s in result.recorder.sent)


def test_C13_C14_two_chargers_follow_priority() -> None:
    result = _run("two_chargers")
    pauses = [s.command.charger_id for s in result.recorder.sent if s.reduction]
    assert pauses
    assert pauses[0] == "drive"  # The lower priority gives way first.


def test_C15_equal_priority_split() -> None:
    result = _run("equal_priority")
    energy = result.figures.energy_to_car_kwh
    assert abs(energy["left"] - energy["right"]) < 1.5


def test_C16_car_drawing_less_leaves_the_rest_to_the_next_charger() -> None:
    _run("car_draws_less")


def test_C21_circuit_rating_shared_by_two_chargers() -> None:
    _run("shared_circuit")


def test_S9_S10_car_at_risk_moves_ahead() -> None:
    from dataclasses import replace

    result = _run("car_at_risk")
    assert result.figures.deadlines_met == {"garage": True, "drive": True}
    without = run_scenario(replace(result.scenario, at_risk_first=False))
    assert without.figures.deadlines_met["drive"] is False  # S10 is what makes it.


def test_S3_S5_S7_offline_car_charges_until_it_stops_itself() -> None:
    _run("car_offline")


def test_S12_car_waits_for_not_before() -> None:
    _run("not_before")


def test_S9_S11_will_miss_notifies_once() -> None:
    result = _run("will_miss")
    assert len(result.recorder.notifications) == 1


def test_L3_L4_L5_loads_shed_in_order_and_restored() -> None:
    result = _run("loads_shed_restored")
    reasons = [c.reason for _, c in result.recorder.shed_sent]
    assert any("turned back on: off for 60 min, its maximum" in r for r in reasons)
    assert result.recorder.minutes_off["water_heater"] <= 61


def test_T2_T3_T7_thermostats_turned_down_and_restored_exactly() -> None:
    result = _run("thermostat_turned_down")
    reasons = [c.reason for _, c in result.recorder.shed_sent]
    assert "living room turned down from 21.0 to 18.0" in reasons[0]
    assert any("bedroom turned down from 20.0 to 17.0" in r for r in reasons)  # setback
    assert any("below 20.5" in r for r in reasons)


def test_house_load_alone_over_budget_notifies_once_an_hour() -> None:
    result = _run("house_alone")
    assert result.figures.hours_over_budget > 0


def test_L6_L7_T9_a_person_interferes() -> None:
    result = _run("person_interferes")
    assert not any(c.reason.startswith("sauna") for _, c in result.recorder.shed_sent)


def test_K9_charger_paused_before_load_shed() -> None:
    _run("shed_after_pause")


def test_N3_L8_T10_restart_in_the_middle_of_an_hour() -> None:
    _run("restart_mid_hour")


def test_B5_B8_B10_month_climbs_a_tariff_step() -> None:
    result = _run("month_climbs_step")
    assert result.recorder.month_averages["2026-01"] <= 10.0
    assert result.figures.highest_hour_kwh > 9.0  # The raised budget was used.


def test_B7_B8_spike_early_in_the_month_keeps_the_static_budget() -> None:
    result = _run("spike_early_in_month")
    assert max(row.budget_kwh for row in result.recorder.rows) == 5.0


def test_B6_reader_month_values_after_installing_mid_month() -> None:
    result = _run("reader_month_values")
    assert max(row.budget_kwh for row in result.recorder.rows) == pytest.approx(13.81)


def test_C8_C9_C10_switchable_charger_moves_phases_instead_of_pausing() -> None:
    result = _run("switchable_charger")
    phases = [c.currents_a for _, c in result.recorder.circuit_sent if "phase" in c.reason]
    assert phases == [(16, 0, 0), (16, 16, 16)]


def test_U6_U7_addon_stops_circuit_falls_to_offline_limit() -> None:
    _run("addon_stops")


def test_U9_limits_sent_again_after_a_charger_reboot() -> None:
    _run("charger_restart")


def test_C6_C11_car_on_one_phase_gets_the_room_there_is() -> None:
    result = _run("one_phase_car")
    assert (
        max(s.command.current_a for s in result.recorder.sent if hasattr(s.command, "current_a"))
        >= 9
    )


def test_U10_safety_net_off_sends_no_circuit_limit() -> None:
    result = _run("safety_net_off")
    assert result.recorder.circuit_sent == []


def test_U4_U8_nothing_changes_sends_only_renewals() -> None:
    result = _run("nothing_changes")
    assert all("renewed" in c.reason or "set" in c.reason for _, c in result.recorder.circuit_sent)


def test_O2_O4_O5_O6_O7_limits_only_charger_never_pauses_and_uses_0_A_last() -> None:
    result = _run("limits_only_charger")
    assert not [s for s in result.recorder.sent if isinstance(s.command, PauseCharger)]


def test_M5_K6_meter_goes_silent_and_safe_mode_starts() -> None:
    result = _run("meter_silent")
    assert any(r.safe_mode for r in result.recorder.rows)


def test_C18_charge_now_skips_the_wait_and_goes_first() -> None:
    _run("charge_now")


def test_C18_excluded_charger_is_left_alone() -> None:
    _run("excluded_charger")


def test_K8_master_switch_hands_everything_back_and_takes_it_again() -> None:
    _run("master_switch")


def test_O10_O11_O12_another_service_changing_the_limit_is_reported_and_logged() -> None:
    result = _run("other_service")
    assert result.final_state is not None
    changes = result.final_state.chargers["garage"].limit_changes
    # The five times another service set 16 A, each seen at the next step; the addon's own
    # limit sent again in between is not logged.
    assert [c.to_a for c in changes] == [16] * 5
    assert all(c.from_a != 16 and c.sent_a == c.from_a for c in changes)
    assert [c.at.astimezone(changes[0].at.tzinfo).strftime("%H:%M") for c in changes] == [
        "16:30",
        "16:32",
        "16:34",
        "16:36",
        "16:38",
    ]


def test_replay_of_recorded_history_drives_the_house_load() -> None:
    _run("replay_sample")


def test_G4_G5_a_generic_charger_stops_at_0_A_and_gets_no_circuit_commands() -> None:
    result = _run("generic_mixed")
    assert {c.circuit_id for _, c in result.recorder.circuit_sent} == {"charger:hoyre"}
    to_generic = [s.command for s in result.recorder.sent if s.command.charger_id == "venstre"]
    assert to_generic and all(type(c).__name__ == "SetChargerLimit" for c in to_generic)
    assert 0 in [c.current_a for c in to_generic if hasattr(c, "current_a")]


def test_G4_a_generic_charger_with_no_way_to_stop_holds_its_minimum() -> None:
    result = _run("generic_no_switch")
    assert not [s for s in result.recorder.sent if isinstance(s.command, PauseCharger)]
    assert (
        min(c.current_a for s in result.recorder.sent if hasattr(c := s.command, "current_a")) == 6
    )
