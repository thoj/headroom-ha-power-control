"""What a charger type can do changes how it is stopped and what is sent to it (G4, G5)."""

from __future__ import annotations

from datetime import timedelta

import pytest

from custom_components.headroom.core import (
    ChargerState,
    ChargerStatus,
    ChargerTraits,
    CircuitConfig,
    ControlState,
    Notify,
    PauseCharger,
    PhaseMode,
    ResumeCharger,
    SetChargerLimit,
    SetCircuitLimit,
    SetCircuitOfflineLimit,
    step,
)
from custom_components.headroom.core.circuit import setup_commands

from .helpers import T0, charging, config, garage, readings, run_constant

# A charger driven by a writable number entity, as the generic type is.
NUMBER_ONLY = ChargerTraits(
    can_pause=False,
    zero_stops=False,
    limit_after_resume_a=None,
    limit_while_paused_a=None,
    circuit_limit=False,
    sets_phase_mode=False,
)
NUMBER_TO_ZERO = ChargerTraits(
    can_pause=False,
    zero_stops=True,
    limit_after_resume_a=None,
    limit_while_paused_a=None,
    circuit_limit=False,
    sets_phase_mode=False,
)
WITH_SWITCH = ChargerTraits(
    can_pause=True,
    zero_stops=False,
    limit_after_resume_a=None,
    limit_while_paused_a=None,
    circuit_limit=False,
    sets_phase_mode=False,
)


def test_G4_a_charger_that_cannot_stop_holds_its_minimum() -> None:
    cfg = config(5.0, [garage(traits=NUMBER_ONLY)])
    # 4.7 kWh usable, 4.5 kW house: 200 W is less than 6 A.
    first = step(cfg, ControlState(), readings(T0, 4500 + 16 * 398, {"g": charging(16)}))
    assert [(type(c), getattr(c, "current_a", None)) for c in first.commands] == [
        (SetChargerLimit, 6)
    ]
    assert not first.state.chargers["g"].paused_by_us
    _, sent, _ = run_constant(
        cfg, T0 + timedelta(seconds=10), timedelta(minutes=10), 4500 + 6 * 398,
        {"g": charging(6)}, first.state,
    )  # fmt: skip
    commands = [c for _, c in sent]
    assert not [c for c in commands if isinstance(c, PauseCharger | SetChargerLimit)]
    assert any(isinstance(c, Notify) for c in commands)  # Step 5: nothing more to reduce.


def test_G4_a_charger_with_no_pause_is_stopped_at_0_A_and_lifted_to_its_minimum() -> None:
    cfg = config(5.0, [garage(traits=NUMBER_TO_ZERO)])
    stopped = step(cfg, ControlState(), readings(T0, 4500 + 16 * 398, {"g": charging(16)}))
    assert [type(c) for c in stopped.commands] == [SetChargerLimit]
    assert stopped.commands[0].current_a == 0
    assert stopped.state.chargers["g"].paused_by_us
    # Later the house is quiet: it is lifted to its minimum, with no resume command.
    later = T0 + timedelta(minutes=10)
    reading = charging(0, power_w=0, status=ChargerStatus.CONNECTED)
    _, sent, _ = run_constant(cfg, later, timedelta(minutes=2), 1000, {"g": reading}, stopped.state)
    commands = [c for _, c in sent]
    assert not [c for c in commands if isinstance(c, ResumeCharger)]
    assert next(c.current_a for c in commands if isinstance(c, SetChargerLimit)) == 6


def test_G4_a_resume_that_keeps_the_limit_sends_one_only_if_needed() -> None:
    cfg = config(5.0, [garage(traits=WITH_SWITCH)])
    paused = ControlState(
        chargers={"g": ChargerState(paused_by_us=True, paused_at=T0 - timedelta(minutes=10))}
    )
    reading = charging(16, power_w=0, status=ChargerStatus.CONNECTED)
    state, sent, _ = run_constant(cfg, T0, timedelta(minutes=2), 1000, {"g": reading}, paused)
    commands = [c for _, c in sent][:2]  # Then resends, as the reading stays at 16 A (U4).
    assert [type(c) for c in commands] == [ResumeCharger, SetChargerLimit]
    assert commands[1].reason == "Garage set to 9 A after resuming"
    assert not state.chargers["g"].limit_follows
    # A charger that already holds the limit gets only the resume.
    held = charging(9, power_w=0, status=ChargerStatus.CONNECTED)
    _, sent, _ = run_constant(cfg, T0, timedelta(minutes=2), 1000, {"g": held}, paused)
    assert [type(c) for _, c in sent] == [ResumeCharger]


def test_G5_a_charger_with_no_circuit_limit_gets_no_circuit_or_phase_commands() -> None:
    cfg = config(5.0, [garage(traits=NUMBER_ONLY)], safety_net=True)
    assert setup_commands(cfg) == ()
    _, sent, _ = run_constant(cfg, T0, timedelta(minutes=30), 1000, {"g": charging(16)})
    assert not [c for _, c in sent if isinstance(c, SetCircuitLimit | SetCircuitOfflineLimit)]


def test_G5_phase_switching_and_shared_circuits_need_a_circuit_limit() -> None:
    with pytest.raises(ValueError, match="cannot switch phases"):
        garage(traits=NUMBER_ONLY, phase_mode=PhaseMode.SWITCHABLE)
    with pytest.raises(ValueError, match="has no circuit limit"):
        config(
            chargers=[garage(traits=NUMBER_ONLY, circuit_id="c")],
            circuits=(CircuitConfig("c", 20),),
        )
