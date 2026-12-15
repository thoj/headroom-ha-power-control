"""Limits-only mode, charge now, excluded chargers and the master switch (O1 to O11, C18, K8)."""

from __future__ import annotations

import json
from datetime import time, timedelta
from typing import Any

import pytest

from custom_components.headroom.core import (
    CarConfig,
    ChargerConfig,
    ChargerState,
    ChargerStatus,
    CircuitConfig,
    ControlMode,
    ControlState,
    LoadConfig,
    LoadReading,
    MeterReading,
    Notify,
    PauseCharger,
    Readings,
    ResumeCharger,
    SetChargerLimit,
    SetCircuitLimit,
    TurnOnLoad,
    set_charge_now,
    set_enabled,
    set_excluded,
    step,
)
from custom_components.headroom.core.state import CircuitState, ShedState

from .helpers import T0, TEN_S, charging, config, garage, readings, run_constant

LIMITS_ONLY = garage(control_mode=ControlMode.LIMITS_ONLY)
WAITING = charging(16, 0.0, ChargerStatus.CONNECTED)
HALF_HOUR = T0 + timedelta(minutes=30)


def drive(**kwargs: Any) -> ChargerConfig:
    return ChargerConfig(id="d", name="Drive", **kwargs)


def limits(result_commands: tuple[object, ...]) -> list[SetChargerLimit]:
    return [c for c in result_commands if isinstance(c, SetChargerLimit)]


# ---------------------------------------------------------------- limits only


def stopped_for(minutes: float) -> ControlState:
    since = T0 - timedelta(minutes=minutes)
    return ControlState(chargers={"g": ChargerState(not_drawing_since=since)})


def test_O4_a_waiting_car_holds_the_minimum_so_charging_begins_low() -> None:
    cfg = config(10.0, [LIMITS_ONLY])
    result = step(cfg, stopped_for(2), readings(T0, 1500, {"g": WAITING}))
    (command,) = result.commands
    assert command == SetChargerLimit("g", 6, command.reason)
    assert command.reason == (
        "Garage held at 6 A while not charging, so charging started by another service begins low"
    )


def test_O5_a_charger_that_is_not_charging_gets_no_share() -> None:
    cfg = config(10.0, [LIMITS_ONLY])
    waiting = charging(6, 0.0, ChargerStatus.CONNECTED)
    result = step(cfg, stopped_for(2), readings(T0, 1500, {"g": waiting}))
    assert result.commands == ()
    assert result.status.chargers["g"].state == "waiting"
    assert result.status.chargers["g"].allocated_a == 0


def test_O2_O6_over_budget_a_limits_only_charger_gets_0_A_and_no_pause() -> None:
    cfg = config(10.0, [LIMITS_ONLY])
    result = step(cfg, ControlState(), readings(HALF_HOUR, 20_000, {"g": charging(16)}, 3.0))
    assert not [c for c in result.commands if isinstance(c, PauseCharger | ResumeCharger)]
    (zero,) = limits(result.commands)
    assert zero.current_a == 0
    assert zero.urgent
    assert zero.reason.startswith("Garage set to 0 A: 6 A does not fit")
    assert result.status.chargers["g"].state == "paused"


def test_O3_the_safety_net_still_covers_a_limits_only_charger() -> None:
    cfg = config(10.0, [LIMITS_ONLY], safety_net=True)
    result = step(cfg, ControlState(), readings(T0, 1500, {"g": WAITING}))
    assert [c for c in result.commands if isinstance(c, SetCircuitLimit)]


def _held_at_zero(paused_for: timedelta) -> ControlState:
    return ControlState(
        chargers={
            "g": ChargerState(
                last_sent_a=0,
                last_sent_at=T0 - paused_for,
                paused_by_us=True,
                paused_at=T0 - paused_for,
                raise_since=T0 - timedelta(minutes=2),
                raise_floor_a=16,
            )
        }
    )


def test_O7_0_A_stays_for_at_least_5_minutes() -> None:
    cfg = config(10.0, [LIMITS_ONLY])
    reading = charging(0, 0.0, ChargerStatus.CONNECTED)
    result = step(cfg, _held_at_zero(timedelta(minutes=4)), readings(T0, 1500, {"g": reading}))
    assert result.commands == ()


def test_O7_after_5_minutes_the_limit_returns_to_the_minimum_without_a_resume() -> None:
    cfg = config(10.0, [LIMITS_ONLY])
    reading = charging(0, 0.0, ChargerStatus.CONNECTED)
    result = step(cfg, _held_at_zero(timedelta(minutes=6)), readings(T0, 1500, {"g": reading}))
    (command,) = result.commands
    assert command == SetChargerLimit("g", 6, command.reason)
    assert command.reason.startswith("Garage limit lifted from 0 A to 6 A: room for it")
    assert not result.state.chargers["g"].paused_by_us


def test_O8_not_before_does_not_apply_in_limits_only_mode() -> None:
    car = CarConfig("c", "Car", 60.0, not_before=time(22, 0))
    cfg = config(10.0, [garage(control_mode=ControlMode.LIMITS_ONLY, car_id="c")], cars=(car,))
    result = step(cfg, ControlState(), readings(T0, 4000, {"g": charging(6)}))
    assert not [c for c in result.commands if isinstance(c, PauseCharger)]
    assert not [c for c in limits(result.commands) if c.current_a == 0]


def test_O8_charge_now_does_not_apply_in_limits_only_mode() -> None:
    with pytest.raises(ValueError, match="limits-only"):
        set_charge_now(config(10.0, [LIMITS_ONLY]), ControlState(), "g", True)


def test_O9_no_warning_about_the_other_service_or_its_charge_plans() -> None:
    waiting_at_6 = charging(6, 0.0, ChargerStatus.CONNECTED)  # As the other service left it.
    _state, sent, _result = run_constant(
        config(10.0, [LIMITS_ONLY]), T0, timedelta(minutes=20), 1500, {"g": waiting_at_6}
    )
    assert not [c for _, c in sent if isinstance(c, Notify)]


def test_O10_the_addon_sets_its_limit_again_when_another_service_changes_it() -> None:
    cfg = config(10.0, [garage(max_current_a=9)])
    state = ControlState(
        chargers={"g": ChargerState(last_sent_a=9, last_sent_at=T0 - timedelta(minutes=5))}
    )
    result = step(cfg, state, readings(T0, 1500 + 16 * 398, {"g": charging(16)}))
    assert limits(result.commands) == [SetChargerLimit("g", 9, limits(result.commands)[0].reason)]


def test_O11_three_changes_by_someone_else_within_an_hour_notify_once() -> None:
    cfg = config(10.0, [garage(max_current_a=9)])
    state = ControlState(
        chargers={"g": ChargerState(last_sent_a=9, last_sent_at=T0 - timedelta(minutes=5))}
    )
    notices: list[str] = []
    now = T0
    for _ in range(4):
        for limit in (9, 16):
            result = step(cfg, state, readings(now, 1500 + limit * 398, {"g": charging(limit)}))
            state = result.state
            notices += [c.reason for c in result.commands if isinstance(c, Notify)]
            now += timedelta(minutes=1)
    assert len(notices) == 1
    assert notices[0].startswith("Another service keeps changing the limit of Garage")


# ---------------------------------------------------------------- charge now


def test_C18_charge_now_skips_the_not_before_time() -> None:
    car = CarConfig("c", "Car", 60.0, not_before=time(22, 0))
    cfg = config(10.0, [garage(car_id="c")], cars=(car,))
    waits = step(cfg, ControlState(), readings(T0, 1500 + 16 * 398, {"g": charging(16)}))
    assert [c for c in waits.commands if isinstance(c, PauseCharger)]
    now_state = set_charge_now(cfg, ControlState(), "g", True)
    goes = step(cfg, now_state, readings(T0, 1500 + 16 * 398, {"g": charging(16)}))
    assert not [c for c in goes.commands if isinstance(c, PauseCharger)]
    assert goes.status.chargers["g"].charge_now


def test_C18_charge_now_goes_first_in_the_share() -> None:
    # Room for one minimum only: the charger with charge now keeps charging.
    cfg = config(4.5, [garage(priority=1), drive(priority=2)])
    state = set_charge_now(cfg, ControlState(), "d", True)
    both = {"g": charging(6), "d": charging(6)}
    result = step(cfg, state, readings(HALF_HOUR, 1500 + 12 * 398, both, 1.8))
    paused = [c.charger_id for c in result.commands if isinstance(c, PauseCharger)]
    assert paused == ["g"]


def test_C18_charge_now_switches_off_when_the_cable_is_unplugged() -> None:
    cfg = config(10.0)
    state = set_charge_now(cfg, ControlState(), "g", True)
    state = step(cfg, state, readings(T0, 3000, {"g": charging(6)})).state
    assert state.chargers["g"].charge_now
    unplugged = charging(None, 0.0, ChargerStatus.DISCONNECTED)
    state = step(cfg, state, readings(T0 + TEN_S, 1500, {"g": unplugged})).state
    assert not state.chargers["g"].charge_now


def test_C18_charge_now_set_before_plugging_in_stays_on() -> None:
    cfg = config(10.0)
    unplugged = charging(None, 0.0, ChargerStatus.DISCONNECTED)
    state = set_charge_now(cfg, ControlState(), "g", True)
    state = step(cfg, state, readings(T0, 1500, {"g": unplugged})).state
    assert state.chargers["g"].charge_now


# ---------------------------------------------------------------- excluded


def test_C18_an_excluded_charger_is_set_to_its_maximum_once_then_left_alone() -> None:
    cfg = config(10.0, safety_net=True)
    state = set_excluded(cfg, ControlState(), "g", True)
    first = step(cfg, state, readings(T0, 4000, {"g": charging(6)}))
    circuit = [c for c in first.commands if isinstance(c, SetCircuitLimit)]
    assert circuit == [SetCircuitLimit("charger:g", "g", (16, 16, 16), 0, circuit[0].reason)]
    assert circuit[0].reason == (
        "Excluded: circuit limit for Garage released at 16/16/16 A with no time to live"
    )
    assert limits(first.commands) == [
        SetChargerLimit("g", 16, "Excluded: Garage set to its maximum 16 A")
    ]
    later = step(
        cfg, first.state, readings(T0 + timedelta(minutes=20), 20_000, {"g": charging(16)})
    )
    assert [c.reason for c in later.commands] == [  # Over budget, and nothing to reduce.
        "Nothing more can be reduced: projected 14.7 kWh against a budget of 10.0"
    ]
    assert later.status.chargers["g"].state == "excluded"


def test_C18_an_excluded_charger_counts_as_house_load() -> None:
    cfg = config(10.0, [garage(), drive()])
    state = set_excluded(cfg, ControlState(), "d", True)
    both = {"g": charging(6), "d": charging(16)}
    result = step(cfg, state, readings(T0, 1000 + 22 * 398, both))
    assert result.status.house_w == pytest.approx(1000 + 16 * 398)


def test_C18_on_a_shared_circuit_an_excluded_charger_takes_its_share_of_the_rating() -> None:
    cfg = config(
        50.0,
        [garage(circuit_id="c"), drive(circuit_id="c")],
        circuits=(CircuitConfig("c", 20),),
    )
    state = set_excluded(cfg, ControlState(), "d", True)
    both = {"g": charging(10), "d": charging(16)}
    result = step(cfg, state, readings(T0, 1000 + 26 * 398, both))
    # 20 A less the 16 A it draws leaves 4 A, below the garage's minimum of 6 A.
    assert [c.charger_id for c in result.commands if isinstance(c, PauseCharger)] == ["g"]


def test_C18_taking_an_excluded_charger_back_sends_its_limits_again() -> None:
    cfg = config(10.0, safety_net=True)
    state = set_excluded(cfg, ControlState(), "g", True)
    state = step(cfg, state, readings(T0, 4000, {"g": charging(6)})).state
    back = set_excluded(cfg, state, "g", False)
    assert not back.chargers["g"].released
    assert not back.circuits["charger:g"].released
    result = step(
        cfg, back, readings(T0 + timedelta(minutes=1), 1500 + 16 * 398, {"g": charging(16)})
    )
    assert [c for c in result.commands if isinstance(c, SetCircuitLimit) and c.ttl_minutes > 0]


# ---------------------------------------------------------------- master switch


def _home() -> tuple[object, ControlState, Readings]:
    heater = LoadConfig("h", "Heater", 2000)
    cfg = config(10.0, loads=(heater,), safety_net=True)
    state = ControlState(
        chargers={"g": ChargerState(paused_by_us=True, paused_at=T0 - timedelta(minutes=20))},
        shed={"h": ShedState(shed=True, shed_at=T0 - timedelta(minutes=10))},
        circuits={"charger:g": CircuitState(sent_a=(16, 16, 16), sent_at=T0)},
    )
    reading = Readings(
        T0,
        MeterReading(1500, T0),
        {"g": charging(6, 0.0, ChargerStatus.CONNECTED)},
        loads={"h": LoadReading(False)},
    )
    return cfg, state, reading


def test_K8_master_switch_off_hands_everything_back() -> None:
    cfg, state, reading = _home()
    off = set_enabled(cfg, state, False)  # type: ignore[arg-type]
    result = step(cfg, off, reading)  # type: ignore[arg-type]
    reasons = [c.reason for c in result.commands]
    assert reasons == [
        "Master switch off: circuit limit for Garage released at 16/16/16 A with no time to live",
        "Master switch off: Garage resumed",
        "Master switch off: Garage set to its maximum 16 A",
        "Heater turned back on: master switch off",
    ]
    assert isinstance(result.commands[1], ResumeCharger)
    assert isinstance(result.commands[3], TurnOnLoad)
    assert not result.status.enabled
    assert result.status.chargers["g"].state == "off"


def test_K8_with_the_master_switch_off_nothing_more_is_sent() -> None:
    cfg, state, reading = _home()
    off = step(cfg, set_enabled(cfg, state, False), reading).state  # type: ignore[arg-type]
    later = Readings(
        T0 + timedelta(minutes=30),
        MeterReading(30_000, T0 + timedelta(minutes=30)),
        {"g": charging(16)},
        loads={"h": LoadReading(True)},
    )
    assert step(cfg, off, later).commands == ()  # type: ignore[arg-type]


def test_K8_master_switch_on_takes_control_back() -> None:
    cfg, state, reading = _home()
    off = step(cfg, set_enabled(cfg, state, False), reading).state  # type: ignore[arg-type]
    on = set_enabled(cfg, off, True)  # type: ignore[arg-type]
    now = T0 + timedelta(minutes=30)
    result = step(cfg, on, Readings(now, MeterReading(30_000, now), {"g": charging(16)}))  # type: ignore[arg-type]
    assert [c for c in result.commands if isinstance(c, SetCircuitLimit) and c.ttl_minutes == 15]
    assert [c for c in result.commands if isinstance(c, PauseCharger | SetChargerLimit)]
    assert result.status.enabled


def test_N3_overrides_and_the_master_switch_survive_a_restart() -> None:
    cfg = config(10.0, [garage(), drive()])
    state = set_charge_now(cfg, ControlState(), "g", True)
    state = set_excluded(cfg, state, "d", True)
    state = set_enabled(cfg, state, False)
    back = ControlState.from_dict(json.loads(json.dumps(state.to_dict())))
    assert back.chargers["g"].charge_now
    assert back.chargers["d"].excluded
    assert not back.enabled


def test_R4_override_setters_do_not_change_the_state_passed_in() -> None:
    cfg = config(10.0)
    state = ControlState()
    before = state.to_dict()
    set_charge_now(cfg, state, "g", True)
    set_excluded(cfg, state, "g", True)
    set_enabled(cfg, state, False)
    assert state.to_dict() == before


def test_C18_an_unknown_charger_is_refused() -> None:
    with pytest.raises(KeyError):
        set_excluded(config(10.0), ControlState(), "nope", True)


# ---------------------------------------------------------------- the other service's stop


def test_O4_a_limit_below_the_minimum_set_by_another_service_is_left_alone() -> None:
    # Tibber or Easee smart charging stops a charger with 4 A at plug-in (probe, 0.0.4).
    # Raising it to 6 A would start charging against that service's plan.
    cfg = config(10.0, [LIMITS_ONLY])
    held = charging(4, 0.0, ChargerStatus.CONNECTED)
    result = step(cfg, ControlState(), readings(T0, 1500, {"g": held}))
    assert result.commands == ()
    assert result.status.chargers["g"].state == "waiting"


def test_O4_a_stop_by_another_service_while_charging_is_not_undone() -> None:
    cfg = config(10.0, [LIMITS_ONLY])
    state = ControlState(
        chargers={"g": ChargerState(last_sent_a=10, last_sent_at=T0 - timedelta(minutes=5))}
    )
    stopping = charging(4, 4 * 230.0)  # Still charging for a moment after the 4 A.
    result = step(cfg, state, readings(T0, 1500 + 4 * 230, {"g": stopping}))
    assert result.commands == ()


def test_O11_in_limits_only_mode_the_other_service_stopping_charging_is_not_counted() -> None:
    cfg = config(10.0, [LIMITS_ONLY])
    state = ControlState(
        chargers={"g": ChargerState(last_sent_a=10, last_sent_at=T0 - timedelta(minutes=5))}
    )
    now = T0
    for _ in range(4):  # Ours, then stopped at 4 A, four times over.
        for limit, status in ((10, ChargerStatus.CHARGING), (4, ChargerStatus.CONNECTED)):
            power = 10 * 398.0 if status is ChargerStatus.CHARGING else 0.0
            reading = charging(limit, power, status)
            result = step(cfg, state, readings(now, 1500 + power, {"g": reading}))
            state = result.state
            assert not [c for c in result.commands if isinstance(c, Notify)]
            now += timedelta(minutes=1)


def test_O7_another_service_changing_the_addons_0_A_takes_over_again() -> None:
    cfg = config(10.0, [LIMITS_ONLY])
    state = _held_at_zero(timedelta(minutes=1))
    zero = charging(0, 0.0, ChargerStatus.CONNECTED)
    state = step(cfg, state, readings(T0, 1500, {"g": zero})).state
    assert state.chargers["g"].paused_by_us
    stopped = charging(4, 0.0, ChargerStatus.CONNECTED)
    result = step(cfg, state, readings(T0 + TEN_S, 1500, {"g": stopped}))
    assert not result.state.chargers["g"].paused_by_us
    assert result.commands == ()  # Not lifted to 6 A later either: that service decides.


def test_O4_a_short_stop_by_the_car_does_not_bring_the_standing_limit() -> None:
    # Høyre's car often stopped for about 6 s and started again by itself (probe 0.0.6).
    # Lowering the limit to 6 A each time would cost a minute or more of charging.
    cfg = config(10.0, [LIMITS_ONLY])
    state = ControlState(
        chargers={"g": ChargerState(last_sent_a=16, last_sent_at=T0 - timedelta(minutes=5))}
    )
    _state, sent, _result = run_constant(
        cfg, T0, timedelta(seconds=110), 1500, {"g": WAITING}, state
    )
    assert sent == []
    _state, sent, _result = run_constant(cfg, T0, timedelta(minutes=3), 1500, {"g": WAITING}, state)
    first_at, first = sent[0]  # The readings stay fixed, so it is sent again later.
    assert isinstance(first, SetChargerLimit) and first.current_a == 6
    assert first_at >= T0 + timedelta(minutes=2)


def _tibber_evening(
    raises_at: set[int], spike: tuple[int, int] = (0, 0)
) -> list[tuple[int, object]]:
    """Limits only with Tibber's smart charging: 4 A until minute 10, then 20 A, and 20 A
    again at each minute in ``raises_at``. The charger takes every limit sent. The house
    draws 3 kW, or 14 kW during ``spike``."""
    cfg, state, now, limit = config(10.0, [LIMITS_ONLY]), ControlState(), T0, 4.0
    sent: list[tuple[int, object]] = []
    for i in range(6 * 70):
        minute = i // 6 if i % 6 == 0 else -1
        if minute == 10 or minute in raises_at:
            limit = 20.0
        on = limit >= 6
        power = limit * 398 if on else 0.0
        house = 14000 if spike[0] <= i / 6 < spike[1] else 3000
        status = ChargerStatus.CHARGING if on else ChargerStatus.CONNECTED
        result = step(
            cfg, state, readings(now, house + power, {"g": charging(limit, power, status)})
        )
        state, now = result.state, now + TEN_S
        for c in result.commands:
            sent.append((i // 6, c))
            if isinstance(c, SetChargerLimit):
                limit = float(c.current_a)
    return sent


def test_O11_U4_in_limits_only_mode_tibber_raising_the_limit_is_capped_every_time() -> None:
    """The real home runs Tibber's smart charging, which starts charging by raising the limit
    and may raise it again. Before 2026-12-15 the fourth raise was a "resend" given up on, and
    the third a notice that another service changes the limit."""
    sent = _tibber_evening({15, 20, 25, 30, 35})
    assert not [c for _, c in sent if isinstance(c, Notify)]
    capped = [m for m, c in sent if isinstance(c, SetChargerLimit) and c.current_a == 16]
    assert capped == [10, 15, 20, 25, 30, 35]


def test_O6_O11_in_limits_only_mode_tibber_raising_the_limit_during_a_stop_is_stopped_again() -> (
    None
):
    sent = _tibber_evening({42, 44, 47, 50}, spike=(40, 55))
    zeros = [m for m, c in sent if isinstance(c, SetChargerLimit) and c.current_a == 0]
    assert zeros == [40, 42, 44, 47, 50]
    assert not [c for _, c in sent if isinstance(c, Notify) and "Another service" in c.reason]
