"""O12: the log of limit changes the addon did not make."""

from __future__ import annotations

import json
from datetime import timedelta

from custom_components.headroom.core import (
    ChargerState,
    ChargerStatus,
    ControlState,
    LimitChange,
    set_excluded,
    step,
)

from .helpers import T0, TEN_S, charging, config, garage, readings

CFG = config(10.0, [garage(max_current_a=9)])  # The target is always 9 A.


def held_at_9() -> ControlState:
    since = T0 - timedelta(minutes=5)
    return ControlState(
        chargers={"g": ChargerState(last_sent_a=9, last_sent_at=since, last_reported_a=9)}
    )


def run(state: ControlState, limits: list[int | None], start=T0) -> ControlState:
    now = start
    for limit in limits:
        reading = charging(limit, 9 * 398.0)
        state = step(CFG, state, readings(now, 1500 + 9 * 398, {"g": reading})).state
        now += TEN_S
    return state


def test_O12_a_change_by_another_service_is_logged() -> None:
    state = run(held_at_9(), [16])
    (change,) = state.chargers["g"].limit_changes
    assert (change.from_a, change.to_a, change.sent_a) == (9, 16, 9)
    assert change.status == "charging"
    assert change.at == T0
    assert change.last_command is None  # The addon sent nothing in this test before.


def test_O12_the_addons_own_limit_is_not_logged_and_its_resend_is_explained() -> None:
    state = run(held_at_9(), [16, 16, 16, 16, 9, 9])  # The addon sets 9 A again (O10).
    changes = state.chargers["g"].limit_changes
    assert [(c.from_a, c.to_a) for c in changes] == [(9, 16)]
    assert state.chargers["g"].last_command == "limit 9 A"


def test_O12_a_change_long_after_the_addons_command_is_logged_with_how_long() -> None:
    state = run(held_at_9(), [16, 16, 16, 16, 9])
    later = T0 + timedelta(minutes=10)
    state = run(state, [20], start=later)
    last = state.chargers["g"].limit_changes[-1]
    assert (last.from_a, last.to_a) == (9, 20)
    assert last.last_command == "limit 9 A"
    assert last.since_command_s is not None and last.since_command_s > 500


def test_O12_easees_0_A_after_a_pause_and_32_A_after_a_resume_are_the_addons_own() -> None:
    state = held_at_9()
    cs = state.chargers["g"]
    cs.last_command, cs.last_command_at, cs.expected_a = "pause", T0 - TEN_S, (0,)
    state = run(state, [0])
    assert state.chargers["g"].limit_changes == ()
    cs = state.chargers["g"]
    cs.last_command, cs.last_command_at, cs.expected_a = "resume", T0 + TEN_S, (32, 9)
    state = run(state, [32], start=T0 + 2 * TEN_S)
    assert state.chargers["g"].limit_changes == ()


def test_O12_unknown_values_and_excluded_chargers_are_not_logged() -> None:
    state = run(held_at_9(), [None, 16])  # Unknown, then known: no change seen.
    assert state.chargers["g"].limit_changes == ()
    excluded = set_excluded(CFG, held_at_9(), "g", True)
    state = run(excluded, [16, 9, 16])
    assert state.chargers["g"].limit_changes == ()
    back = set_excluded(CFG, state, "g", False)
    state = run(back, [9])  # Taken back: no change against a value from before.
    assert state.chargers["g"].limit_changes == ()


def test_O12_the_log_keeps_the_last_50_and_survives_a_restart() -> None:
    state = held_at_9()
    for i in range(60):  # Someone flips it between 16 and 20, far from any command.
        state = run(state, [16 if i % 2 else 20], start=T0 + timedelta(minutes=i))
    changes = state.chargers["g"].limit_changes
    assert len(changes) == 50
    back = ControlState.from_dict(json.loads(json.dumps(state.to_dict())))
    assert back.chargers["g"].limit_changes == changes
    assert isinstance(back.chargers["g"].limit_changes[0], LimitChange)


def test_R4_logging_does_not_change_the_state_passed_in() -> None:
    state = held_at_9()
    before = state.to_dict()
    step(CFG, state, readings(T0, 1500 + 9 * 398, {"g": charging(16, 9 * 398.0)}))
    assert state.to_dict() == before


def test_O12_status_is_the_charger_status_value() -> None:
    reading = charging(16, 0.0, ChargerStatus.CONNECTED)
    result = step(CFG, held_at_9(), readings(T0, 1500, {"g": reading}))
    assert result.state.chargers["g"].limit_changes[0].status == "connected"
