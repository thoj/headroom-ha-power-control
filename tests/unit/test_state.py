from __future__ import annotations

import json
from datetime import timedelta

import pytest

from custom_components.headroom.core import ControlState
from custom_components.headroom.core.state import ChargerState

from .helpers import T0, charging, config, run_constant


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
