"""Several chargers, circuits and cars in the control step (C13 to C16, S1 to S12)."""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, time, timedelta

import pytest

from custom_components.headroom.core import (
    BudgetConfig,
    CarConfig,
    CarReading,
    ChargerConfig,
    ChargerReading,
    ChargerStatus,
    CircuitConfig,
    ControlConfig,
    ControlState,
    DeadlineStatus,
    MeterReading,
    Notify,
    PauseCharger,
    Readings,
    SetChargerLimit,
    StepResult,
    step,
)

from .helpers import T0, TEN_S, charging

CAR = CarConfig("car", "Tesla", capacity_kwh=60, ready_by=time(7))
TWO = (ChargerConfig("g", "Garage", priority=1), ChargerConfig("d", "Drive", priority=2))


def cfg(
    *,
    budget: float = 10.0,
    chargers: tuple[ChargerConfig, ...] | None = None,
    cars: tuple[CarConfig, ...] = (CAR,),
    **kwargs: object,
) -> ControlConfig:
    if chargers is None:
        chargers = (ChargerConfig("g", "Garage", car_id="car"),)
    kwargs.setdefault("safety_net", False)  # The safety net has tests of its own.
    return ControlConfig(BudgetConfig(budget), chargers, cars=cars, **kwargs)  # type: ignore[arg-type]


def run(
    config: ControlConfig,
    chargers: dict[str, ChargerReading],
    *,
    meter_w: float = 2000,
    start: datetime = T0,
    minutes: float = 0,
    cars: dict[str, CarReading] | None = None,
    state: ControlState | None = None,
) -> tuple[ControlState, list[object], StepResult]:
    state = state or ControlState()
    sent: list[object] = []
    now = start
    result = None
    while now <= start + timedelta(minutes=minutes):
        result = step(
            config, state, Readings(now, MeterReading(meter_w, now), chargers, cars or {})
        )
        state = result.state
        sent += result.commands
        now += TEN_S
    assert result is not None
    return state, sent, result


# ---------------------------------------------------------------- configuration


def test_config_rejects_unknown_circuit_and_car() -> None:
    with pytest.raises(ValueError, match="unknown circuit"):
        cfg(chargers=(ChargerConfig("g", "Garage", circuit_id="x"),))
    with pytest.raises(ValueError, match="unknown car"):
        cfg(chargers=(ChargerConfig("g", "Garage", car_id="x"),))


def test_config_rejects_one_car_at_two_chargers() -> None:
    with pytest.raises(ValueError, match="two chargers"):
        cfg(chargers=(ChargerConfig("g", "G", car_id="car"), ChargerConfig("d", "D", car_id="car")))


@pytest.mark.parametrize(
    "kwargs",
    [
        {"capacity_kwh": 0},
        {"capacity_kwh": 60, "target_pct": 40},
        {"capacity_kwh": 60, "efficiency": 0.5},
        {"capacity_kwh": 60, "assumed_soc_pct": 120},
    ],
)
def test_car_config_is_checked(kwargs: dict[str, float]) -> None:
    with pytest.raises(ValueError):
        CarConfig("c", "Car", **kwargs)


def test_circuit_config_is_checked() -> None:
    with pytest.raises(ValueError):
        CircuitConfig("c", 4)


# ---------------------------------------------------------------- chargers


def test_C14_lower_priority_reduced_first() -> None:
    config = cfg(
        chargers=(
            ChargerConfig("g", "Garage", priority=1),
            ChargerConfig("d", "Drive", priority=2),
        ),
        cars=(),
    )
    # 9.7 kW allowed, 4 kW house, both at 16 A: 5.7 kW left, 14 A: Garage 8, Drive 6.
    meter = 4000 + 2 * 16 * 398
    _, sent, _ = run(config, {"g": charging(16), "d": charging(16)}, meter_w=meter)
    limits = {c.charger_id: c.current_a for c in sent if isinstance(c, SetChargerLimit)}
    assert limits == {"g": 8, "d": 6}
    assert [c.charger_id for c in sent] == ["d", "g"]  # The lowest rank is reduced first.


def test_C15_equal_priority_split_evenly() -> None:
    config = cfg(
        chargers=(ChargerConfig("a", "A", priority=1), ChargerConfig("b", "B", priority=1)),
        cars=(),
    )
    meter = 1500 + 2 * 16 * 398  # 8.2 kW for both: 20 A.
    _, sent, _ = run(config, {"a": charging(16), "b": charging(16)}, meter_w=meter)
    assert {c.charger_id: c.current_a for c in sent if isinstance(c, SetChargerLimit)} == {
        "a": 10,
        "b": 10,
    }


def test_C21_circuit_rating_shared_by_its_chargers() -> None:
    config = cfg(
        budget=25,
        chargers=(
            ChargerConfig("h", "Høyre", circuit_id="c", priority=1),
            ChargerConfig("v", "Venstre", circuit_id="c", priority=2),
        ),
        circuits=(CircuitConfig("c", 20),),
        cars=(),
    )
    meter = 1000 + 2 * 16 * 398
    _, sent, result = run(config, {"h": charging(16), "v": charging(16)}, meter_w=meter)
    limits = {c.charger_id: c.current_a for c in sent if isinstance(c, SetChargerLimit)}
    assert limits == {"h": 14, "v": 6}
    assert result.status.chargers["h"].state == "limited"


def test_C16_car_that_stopped_drawing_gets_no_share() -> None:
    config = cfg(
        chargers=(
            ChargerConfig("g", "Garage", priority=1),
            ChargerConfig("d", "Drive", priority=2),
        ),
        cars=(),
    )
    idle = charging(16, power_w=0, status=ChargerStatus.CONNECTED)
    # 9.7 kW allowed, 2 kW house plus Drive at 6 A: Garage's car draws nothing.
    state, _, _ = run(config, {"g": idle, "d": charging(6)}, meter_w=2000 + 6 * 398, minutes=1.9)
    _, sent, result = run(
        config,
        {"g": idle, "d": charging(6)},
        meter_w=2000 + 6 * 398,
        start=T0 + timedelta(minutes=2),
        minutes=1.5,
        state=state,
    )
    assert result.status.chargers["g"].state == "waiting"
    assert not any(getattr(c, "charger_id", None) == "g" for c in sent)
    raised = [c for c in sent if isinstance(c, SetChargerLimit) and c.charger_id == "d"]
    assert raised
    assert raised[-1].current_a == 16


def test_C16_car_drawing_less_counted_at_its_real_draw() -> None:
    config = cfg(
        chargers=(
            ChargerConfig("g", "Garage", priority=1),
            ChargerConfig("d", "Drive", priority=2),
        ),
        cars=(),
    )
    # Garage is offered 16 A, its car takes 10 A. 8.2 kW for chargers is 20 A.
    garage = charging(16, power_w=10 * 398)
    drive = charging(6)
    meter = 1500 + 10 * 398 + 6 * 398
    state, sent, _ = run(config, {"g": garage, "d": drive}, meter_w=meter, minutes=1.5)
    assert not any(getattr(c, "charger_id", None) == "d" for c in sent)
    _, sent, _ = run(
        config,
        {"g": garage, "d": drive},
        meter_w=meter,
        start=T0 + timedelta(minutes=1, seconds=40),
        minutes=1.5,
        state=state,
    )
    raised = [c for c in sent if isinstance(c, SetChargerLimit) and c.charger_id == "d"]
    assert raised
    assert raised[-1].current_a == 10
    assert not any(getattr(c, "charger_id", None) == "g" for c in sent)


# ---------------------------------------------------------------- cars


def test_S1_charger_without_car_has_no_plan() -> None:
    _, _, result = run(cfg(chargers=(ChargerConfig("g", "Garage"),), cars=()), {"g": charging()})
    assert result.status.cars == {}


def test_S3_plug_in_uses_the_assumed_charge() -> None:
    _, _, result = run(cfg(), {"g": charging()})
    car = result.status.cars["car"]
    assert car.soc_pct == pytest.approx(40, abs=0.01)
    assert not car.soc_is_real
    assert car.energy_needed_kwh == pytest.approx(40 / 100 * 60 / 0.9, abs=0.01)


def test_S4_value_written_to_the_assumed_entity_is_used() -> None:
    cars = {"car": CarReading(assumed_set_pct=70, assumed_set_at=T0)}
    _, _, result = run(cfg(), {"g": charging()}, cars=cars)
    assert result.status.cars["car"].soc_pct == pytest.approx(70, abs=0.01)


def test_S5_assumed_charge_moves_up_with_session_energy() -> None:
    state, _, _ = run(cfg(), {"g": replace(charging(), session_energy_kwh=2.0)})
    reading = {"g": replace(charging(), session_energy_kwh=8.0)}
    _, _, result = run(cfg(), reading, start=T0 + TEN_S, state=state)
    # 6 kWh at 90 % into 60 kWh: 9 points.
    assert result.status.cars["car"].soc_pct == pytest.approx(49)


def test_S5_without_session_energy_the_charger_power_is_used() -> None:
    _, _, result = run(cfg(), {"g": charging(16, power_w=6000)}, minutes=60)
    # 6 kW for an hour: 6 kWh at 90 % into 60 kWh is 9 points.
    assert result.status.cars["car"].soc_pct == pytest.approx(49, abs=0.1)


def test_S6_fresh_real_charge_replaces_the_assumed_one() -> None:
    cars = {"car": CarReading(soc_pct=65, soc_updated_at=T0)}
    _, _, result = run(cfg(), {"g": charging()}, cars=cars)
    assert result.status.cars["car"].soc_pct == 65
    assert result.status.cars["car"].soc_is_real


def test_S7_assumed_charge_at_target_does_not_end_the_session() -> None:
    cars = {"car": CarReading(assumed_set_pct=95, assumed_set_at=T0)}
    _, sent, result = run(cfg(), {"g": charging(16)}, cars=cars, minutes=5)
    assert result.status.cars["car"].energy_needed_kwh == 0
    assert not any(isinstance(c, PauseCharger) for c in sent)
    assert result.status.chargers["g"].allocated_a == 16


def test_S9_S10_at_risk_car_moves_ahead_of_priority() -> None:
    small = CarConfig("small", "Small", capacity_kwh=40, ready_by=time(7))
    big = CarConfig("big", "Big", capacity_kwh=100, ready_by=time(7))
    chargers = (
        ChargerConfig("g", "Garage", priority=1, car_id="small"),
        ChargerConfig("d", "Drive", priority=2, car_id="big"),
    )
    night = T0.replace(hour=22)
    cars = {
        "small": CarReading(soc_pct=70, soc_updated_at=night),  # 4.4 kWh, on track
        "big": CarReading(soc_pct=30, soc_updated_at=night),  # 56 kWh, at risk
    }
    meter = 1500 + 2 * 16 * 398  # 8.2 kW: 20 A for both.
    for at_risk_first, expected in ((True, {"g": 6, "d": 14}), (False, {"g": 14, "d": 6})):
        config = cfg(chargers=chargers, cars=(small, big), at_risk_first=at_risk_first)
        _, sent, result = run(
            config, {"g": charging(16), "d": charging(16)}, meter_w=meter, start=night, cars=cars
        )
        assert result.status.cars["big"].deadline is DeadlineStatus.AT_RISK
        limits = {c.charger_id: c.current_a for c in sent if isinstance(c, SetChargerLimit)}
        assert limits == expected


def test_S11_will_miss_is_notified_once() -> None:
    late = T0.replace(hour=5)
    cars = {"car": CarReading(soc_pct=10, soc_updated_at=late)}
    _, sent, result = run(cfg(), {"g": charging()}, start=late, minutes=5, cars=cars)
    notices = [c for c in sent if isinstance(c, Notify)]
    assert len(notices) == 1
    assert "Tesla will miss 80 % by 07:00" in notices[0].reason
    assert result.status.cars["car"].deadline is DeadlineStatus.WILL_MISS
    assert result.status.cars["car"].finish_at is not None


def test_S11_unplugging_starts_a_new_session() -> None:
    late = T0.replace(hour=5)
    cars = {"car": CarReading(soc_pct=10, soc_updated_at=late)}
    state, _, _ = run(cfg(), {"g": charging()}, start=late, cars=cars)
    unplugged = ChargerReading(ChargerStatus.DISCONNECTED)
    state, _, result = run(cfg(), {"g": unplugged}, start=late + TEN_S, state=state, cars=cars)
    assert result.status.cars["car"].deadline is DeadlineStatus.NO_PLAN
    _, sent, _ = run(cfg(), {"g": charging()}, start=late + 2 * TEN_S, state=state, cars=cars)
    assert any(isinstance(c, Notify) for c in sent)


def test_S12_car_waits_for_its_not_before_time() -> None:
    car = replace(CAR, not_before=time(22))
    _, sent, result = run(cfg(cars=(car,)), {"g": charging()})
    assert [c.reason for c in sent if isinstance(c, PauseCharger)] == [
        "Garage paused: waiting until 22:00"
    ]
    assert result.status.chargers["g"].state == "waiting"


def test_S12_car_resumes_at_its_not_before_time() -> None:
    car = replace(CAR, not_before=time(22))
    config = cfg(cars=(car,))
    state, _, _ = run(config, {"g": charging()}, start=T0.replace(hour=21, minute=50))
    paused = ChargerReading(ChargerStatus.PAUSED, reported_limit_a=16)
    _, sent, _ = run(config, {"g": paused}, start=T0.replace(hour=22), minutes=2, state=state)
    assert any("resumed" in getattr(c, "reason", "") for c in sent)


def test_cars_without_an_online_charger_show_no_plan() -> None:
    _, _, result = run(cfg(), {})
    assert result.status.cars["car"].deadline is DeadlineStatus.NO_PLAN


def test_C5_charger_paused_by_us_that_reports_connected_stays_paused() -> None:
    # Easee reports awaiting start, not paused, after a pause command.
    config = cfg(chargers=(ChargerConfig("g", "Garage"),), cars=())
    state, sent, _ = run(config, {"g": charging(16)}, meter_w=14000)
    assert any(isinstance(c, PauseCharger) for c in sent)
    waiting = ChargerReading(ChargerStatus.CONNECTED, reported_limit_a=16)
    state, _, _ = run(config, {"g": waiting}, meter_w=8000, start=T0 + TEN_S, state=state)
    assert state.charger("g").paused_by_us
    resumed = charging(16)
    state, _, _ = run(config, {"g": resumed}, meter_w=8000, start=T0 + 2 * TEN_S, state=state)
    assert not state.charger("g").paused_by_us


def test_S5_a_session_energy_reading_that_lags_does_not_hold_the_charge_back() -> None:
    # The real chargers' session energy stayed at 0 through 13 minutes of charging (probe,
    # 0.0.4). The power added up counts; the reading only when it is higher.
    reading = {"g": replace(charging(16, power_w=6000), session_energy_kwh=0.0)}
    _, _, result = run(cfg(), reading, minutes=60)
    assert result.status.cars["car"].soc_pct == pytest.approx(49, abs=0.1)


def test_S7_S9_a_car_the_charger_reports_done_is_not_at_risk() -> None:
    """Seen on the real home, 2026-12-15: Easee said completed, the card said At risk."""
    late = T0.replace(hour=2)  # 40 % assumed: 26.7 kWh in 5 hours is more than 6 A gives.
    done = ChargerReading(status=ChargerStatus.DONE, power_w=0.0, reported_limit_a=16.0)
    state, _, result = run(cfg(), {"g": charging(16)}, start=late)
    assert result.status.cars["car"].deadline is DeadlineStatus.AT_RISK
    _, _, result = run(cfg(), {"g": done}, start=late + TEN_S, state=state)
    car = result.status.cars["car"]
    assert car.deadline is DeadlineStatus.ON_TRACK  # S7: the car decided it is full.
    assert car.energy_needed_kwh == 0
    assert car.finish_at is None
    assert car.soc_pct == pytest.approx(40, abs=1)  # The charge is not made up.
    # When the car starts again, its deadline is worked out at once.
    _, _, result = run(cfg(), {"g": charging(16)}, start=late + 2 * TEN_S, state=state)
    assert result.status.cars["car"].deadline is DeadlineStatus.AT_RISK


def test_S9_S11_a_small_drop_after_reaching_the_target_is_not_a_miss() -> None:
    """The real home, 2026-12-15: the Tesla reached 80 %, fell to 79 % at 06:05 as it began
    preheating, and was reported at 06:54 as missing 80 % by 07:00."""
    waiting = ChargerReading(status=ChargerStatus.CONNECTED, power_w=0.0, reported_limit_a=16.0)
    night = T0.replace(hour=4)
    full = {"car": CarReading(soc_pct=80, soc_updated_at=night)}
    state, _, _ = run(cfg(), {"g": waiting}, start=night, cars=full)
    drop = T0.replace(hour=6, minute=5)
    cars = {"car": CarReading(soc_pct=79, soc_updated_at=drop)}
    state, sent, result = run(cfg(), {"g": waiting}, start=drop, cars=cars, state=state, minutes=54)
    car = result.status.cars["car"]
    assert car.deadline is DeadlineStatus.ON_TRACK
    assert car.energy_needed_kwh == 0
    assert not any(isinstance(c, Notify) for c in sent)
    # A larger drop opens the deadline again.
    low = {"car": CarReading(soc_pct=76, soc_updated_at=drop + timedelta(minutes=55))}
    _, sent, result = run(
        cfg(), {"g": waiting}, start=drop + timedelta(minutes=55), cars=low, state=state
    )
    assert result.status.cars["car"].energy_needed_kwh > 0
    assert any(isinstance(c, Notify) for c in sent)  # 2.7 kWh in 4 minutes: will miss.


def test_S9_reaching_the_target_counts_only_for_that_target_and_session() -> None:
    night = T0.replace(hour=4)
    full = {"car": CarReading(soc_pct=80, soc_updated_at=night)}
    state, _, _ = run(cfg(), {"g": charging(16)}, start=night, cars=full)
    later = night + TEN_S
    dropped = {"car": CarReading(soc_pct=79, soc_updated_at=later)}
    raised = cfg(cars=(replace(CAR, target_pct=82),))
    _, _, result = run(raised, {"g": charging(16)}, start=later, cars=dropped, state=state)
    assert result.status.cars["car"].energy_needed_kwh > 0  # A new target: not reached yet.
    gone = ChargerReading(status=ChargerStatus.DISCONNECTED, power_w=0.0, reported_limit_a=16.0)
    state, _, _ = run(cfg(), {"g": gone}, start=later, cars=dropped, state=state)
    _, _, result = run(cfg(), {"g": charging(16)}, start=later + TEN_S, cars=dropped, state=state)
    assert result.status.cars["car"].energy_needed_kwh > 0  # A new session starts afresh.


def test_S7_a_finished_car_stays_done_when_only_the_status_changes() -> None:
    """The real home, 2026-12-16: the Leaf finished at 00:59; at 06:39 Tibber's 4 A turned
    Easee's completed into awaiting start, and the Leaf, assumed at 69 %, was reported as
    missing 80 % by 07:00."""
    early = T0.replace(hour=6, minute=30)
    done = ChargerReading(status=ChargerStatus.DONE, power_w=0.0, reported_limit_a=20.0)
    waiting = replace(done, status=ChargerStatus.CONNECTED, reported_limit_a=4.0)
    state, _, _ = run(cfg(), {"g": charging(16)}, start=early - TEN_S)
    state, _, _ = run(cfg(), {"g": done}, start=early, state=state, minutes=1)
    state, sent, result = run(
        cfg(), {"g": waiting}, start=early + timedelta(minutes=2), state=state, minutes=20
    )
    assert result.status.cars["car"].energy_needed_kwh == 0
    assert result.status.cars["car"].deadline is DeadlineStatus.ON_TRACK
    assert not [c for c in sent if isinstance(c, Notify)]
    # Drawing power again is a car charging again: what it needs counts once more.
    _, _, result = run(cfg(), {"g": charging(16)}, start=early + timedelta(minutes=23), state=state)
    assert result.status.cars["car"].energy_needed_kwh > 0


def test_C23_a_done_charger_on_a_shared_circuit_is_held_at_its_minimum() -> None:
    """The real home, 2026-12-16: Høyre's Leaf finished with Høyre at 20 A, Easee kept the
    whole 20 A circuit for Høyre all night, and Venstre offered the Tesla 0 A."""
    config = cfg(
        budget=25,
        chargers=(
            ChargerConfig("h", "Høyre", circuit_id="c", priority=1),
            ChargerConfig("v", "Venstre", circuit_id="c", priority=2),
        ),
        circuits=(CircuitConfig("c", 20),),
        cars=(),
    )
    done = ChargerReading(status=ChargerStatus.DONE, power_w=0.0, reported_limit_a=20.0)
    _, sent, result = run(config, {"h": done, "v": charging(16)}, meter_w=1000 + 16 * 398)
    limits = {c.charger_id: c.current_a for c in sent if isinstance(c, SetChargerLimit)}
    assert limits["h"] == 6
    assert limits.get("v", 16) <= 14  # The circuit less Høyre's 6 A.
    assert result.status.chargers["h"].state == "done"


def test_C23_a_done_charger_alone_on_its_circuit_is_left_alone() -> None:
    done = ChargerReading(status=ChargerStatus.DONE, power_w=0.0, reported_limit_a=20.0)
    _, sent, _ = run(cfg(), {"g": done})
    assert not [c for c in sent if isinstance(c, SetChargerLimit)]


def test_C16_S7_a_finished_car_its_charger_calls_waiting_again_gets_no_room() -> None:
    """The real home, 00:59 on 2026-12-18: Easee turned the full Tesla's completed into
    awaiting start. Room was kept for it to start at its limit, so the dehumidifier was shed
    and the other charger was cut from 20 A to 6 A for a few minutes."""
    config = cfg(
        chargers=(
            ChargerConfig("g", "Garage", car_id="car", priority=1),
            ChargerConfig("d", "Drive", priority=2),
        )
    )
    done = ChargerReading(status=ChargerStatus.DONE, power_w=0.0, reported_limit_a=16.0)
    waiting = replace(done, status=ChargerStatus.CONNECTED)
    meter = 2000 + 16 * 398  # The house and Drive at 16 A.
    state, _, _ = run(config, {"g": done, "d": charging(16)}, meter_w=meter, minutes=1)
    later = T0 + timedelta(minutes=2)
    _, sent, result = run(
        config,
        {"g": waiting, "d": charging(16)},
        meter_w=meter,
        start=later,
        state=state,
        minutes=2,
    )
    assert result.status.chargers["g"].state == "done"
    assert not [c for c in sent if getattr(c, "charger_id", None) == "d"]  # Drive keeps 16 A.
    # Drawing again is a charging car again, and it shares as before.
    _, _, result = run(
        config,
        {"g": charging(16), "d": charging(16)},
        meter_w=meter + 16 * 398,
        start=later + timedelta(minutes=3),
        state=state,
    )
    assert result.status.chargers["g"].state != "done"


def test_C16_a_car_still_short_of_its_target_keeps_its_room_while_waiting() -> None:
    config = cfg(
        chargers=(
            ChargerConfig("g", "Garage", car_id="car", priority=1),
            ChargerConfig("d", "Drive", priority=2),
        )
    )
    waiting = ChargerReading(status=ChargerStatus.CONNECTED, power_w=0.0, reported_limit_a=16.0)
    _, _, result = run(config, {"g": waiting, "d": charging(16)}, meter_w=2000 + 16 * 398)
    assert result.status.chargers["g"].state != "done"
