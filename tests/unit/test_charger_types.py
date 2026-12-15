"""Charger types: what each sends and can do (G1, G2, G4, G5, C4)."""

from __future__ import annotations

from datetime import timedelta

import pytest

from custom_components.headroom.chargers import (
    FORBIDDEN_CALLS,
    ServiceCall,
    charger_type,
    traits_for,
)
from custom_components.headroom.chargers.easee_actions import EaseeActions
from custom_components.headroom.chargers.generic_actions import GenericActions
from custom_components.headroom.config import charger_config
from custom_components.headroom.core import (
    ChargerTraits,
    PauseCharger,
    PhaseMode,
    ResumeCharger,
    SetChargerLimit,
    SetChargerPhaseMode,
    SetCircuitLimit,
    Stop,
)
from simulator.generic import SimNumberCharger

from .helpers import T0

GENERIC = {
    "charger_type": "generic",
    "limit_entity": "number.wallbox_limit",
    "power_entity": "sensor.wallbox_power",
    "charge_switch_entity": "input_boolean.wallbox_charging",
}


def test_G1_a_charger_saved_before_types_existed_is_an_easee_charger() -> None:
    assert charger_type({}) == "easee"
    assert traits_for({"name": "Høyre"}) == ChargerTraits()
    with pytest.raises(ValueError, match="unknown charger type"):
        charger_type({"charger_type": "zappi"})


def test_G2_a_generic_limit_is_written_to_its_number() -> None:
    actions = GenericActions.from_data(GENERIC)
    assert actions.call(SetChargerLimit("g", 9, "r")) == ServiceCall(
        "number", "set_value", {"entity_id": "number.wallbox_limit", "value": 9}
    )
    helper = GenericActions.from_data(GENERIC | {"limit_entity": "input_number.wb"})
    assert helper.call(SetChargerLimit("g", 7, "r")).domain == "input_number"


def test_G2_a_generic_pause_turns_its_switch_off_and_a_resume_on() -> None:
    actions = GenericActions.from_data(GENERIC)
    switch = {"entity_id": "input_boolean.wallbox_charging"}
    assert actions.call(PauseCharger("g", "r")) == ServiceCall("input_boolean", "turn_off", switch)
    assert actions.call(ResumeCharger("g", "r")) == ServiceCall("input_boolean", "turn_on", switch)


def test_G4_a_generic_charger_pauses_with_a_switch_and_stops_at_0_A_if_its_number_can() -> None:
    assert charger_config("g", GENERIC | {"name": "Wallbox"}).stop is Stop.PAUSE
    number_only = {k: v for k, v in GENERIC.items() if k != "charge_switch_entity"}
    assert charger_config("g", number_only | {"name": "Wallbox"}).stop is Stop.HOLD
    zero = number_only | {"name": "Wallbox", "zero_stops": True}
    assert charger_config("g", zero).stop is Stop.ZERO
    resumed = traits_for(GENERIC)
    assert resumed.limit_after_resume_a is None and resumed.limit_while_paused_a is None


def test_G5_a_generic_charger_has_no_circuit_or_phase_commands() -> None:
    traits = traits_for(GENERIC)
    assert not traits.circuit_limit and not traits.sets_phase_mode
    actions = GenericActions.from_data(
        {k: v for k, v in GENERIC.items() if k != "charge_switch_entity"}
    )
    for command in (
        SetCircuitLimit("c", "g", (16, 16, 16), 15, "r"),
        SetChargerPhaseMode("g", PhaseMode.THREE, "r"),
        PauseCharger("g", "r"),  # No switch: nothing to pause it with.
    ):
        with pytest.raises(LookupError):
            actions.call(command)
    with pytest.raises(ValueError, match="cannot switch phases"):
        charger_config("g", GENERIC | {"name": "Wallbox", "phase_mode": "switchable"})


def test_C4_the_maximum_limit_actions_are_forbidden_for_every_type() -> None:
    assert ("easee", "set_charger_max_limit") in FORBIDDEN_CALLS
    assert ("easee", "set_circuit_max_limit") in FORBIDDEN_CALLS
    with pytest.raises(LookupError, match="no Easee serial"):
        EaseeActions(None).call(SetChargerLimit("g", 9, "r"))


def test_G2_the_simulated_number_refuses_values_outside_its_range() -> None:
    charger = SimNumberCharger(id="wb", apply_delay=timedelta(0), number_min_a=6)
    call = GenericActions.from_data({"limit_entity": "number.wb_limit"}).call
    charger.call_service(call(SetChargerLimit("wb", 10, "r")), T0)
    charger.apply_due(T0)
    assert charger.reading().reported_limit_a == 10
    with pytest.raises(ValueError, match="outside"):
        charger.call_service(call(SetChargerLimit("wb", 0, "r")), T0)
