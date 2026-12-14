from __future__ import annotations

import json
from datetime import timedelta

import pytest

from custom_components.headroom.core import ControlState
from custom_components.headroom.core.state import ChargerState

from .helpers import T0, charging, config, garage, run_constant


def test_R5_state_round_trips_through_json() -> None:
    state, _, _ = run_constant(config(5.0), T0, timedelta(minutes=70), 9000, {"g": charging(16)})
    assert state.hourly_totals
    restored = ControlState.from_dict(json.loads(json.dumps(state.to_dict())))
    assert restored == state


def test_R5_empty_state_round_trips() -> None:
    assert ControlState.from_dict(ControlState().to_dict()) == ControlState()
    assert ControlState.from_dict({}) == ControlState()


def test_R5_copy_is_independent() -> None:
    state = ControlState(chargers={"g": ChargerState(last_sent_a=10)})
    copy = state.copy()
    copy.charger("g").last_sent_a = 6
    copy.charger("new")
    assert state.chargers == {"g": ChargerState(last_sent_a=10)}


def test_N3_restart_mid_hour_keeps_energy_so_far() -> None:
    cfg = config(10.0)
    state, _, _ = run_constant(cfg, T0, timedelta(minutes=30), 3600, {})
    restored = ControlState.from_dict(json.loads(json.dumps(state.to_dict())))
    _, _, after = run_constant(
        cfg, T0 + timedelta(minutes=30, seconds=10), timedelta(minutes=10), 3600, {}, state=restored
    )
    assert after.status.energy_kwh == pytest.approx(3.6 * (40 * 60 + 10) / 3600)


def test_N3_assumed_charge_survives_a_restart() -> None:
    from custom_components.headroom.core import CarConfig, CarReading, Readings, step

    cfg = config(10.0, [garage(car_id="car")], cars=(CarConfig("car", "Car", capacity_kwh=60),))
    reading = Readings(T0, None, {"g": charging(16)}, {"car": CarReading(70, None, 55, T0)})
    state = step(cfg, ControlState(), reading).state
    restored = ControlState.from_dict(json.loads(json.dumps(state.to_dict())))
    assert restored == state
    assert restored.car("car").assumed_base_pct == 55
