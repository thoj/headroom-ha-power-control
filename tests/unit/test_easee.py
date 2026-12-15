from __future__ import annotations

from datetime import timedelta

import pytest

from custom_components.headroom.chargers.calls import ServiceCall
from custom_components.headroom.chargers.easee_actions import FORBIDDEN_SERVICES, to_service_call
from custom_components.headroom.core import PauseCharger, ResumeCharger, SetChargerLimit
from simulator.car import SimCar
from simulator.easee import ForbiddenActionError, SimEaseeCharger

from .helpers import T0


def test_C3_limit_sent_with_set_charger_dynamic_limit() -> None:
    call = to_service_call(SetChargerLimit("g", 10, "why"), "EH123456")
    assert call == ServiceCall(
        "easee", "set_charger_dynamic_limit", {"charger_id": "EH123456", "current": 10}
    )


def test_U5_charger_limit_has_no_time_to_live() -> None:
    call = to_service_call(SetChargerLimit("g", 10, "why"), "EH123456")
    assert "time_to_live" not in call.data


def test_C5_pause_and_resume_use_action_command() -> None:
    assert to_service_call(PauseCharger("g", "why"), "EH1").data == {
        "charger_id": "EH1",
        "action_command": "pause",
    }
    assert to_service_call(ResumeCharger("g", "why"), "EH1").data == {
        "charger_id": "EH1",
        "action_command": "resume",
    }
    assert to_service_call(PauseCharger("g", "why"), "EH1").service == "action_command"


def test_C4_max_limit_actions_are_forbidden() -> None:
    assert {"set_charger_max_limit", "set_circuit_max_limit"} == FORBIDDEN_SERVICES
    charger = SimEaseeCharger("g")
    for service in FORBIDDEN_SERVICES:
        with pytest.raises(ForbiddenActionError):
            charger.call_service(ServiceCall("easee", service, {"current": 32}), T0)


def test_unknown_command_has_no_action() -> None:
    with pytest.raises(TypeError):
        to_service_call("nonsense", "EH1")  # type: ignore[arg-type]


def test_sim_charger_rounds_down_and_applies_after_delay() -> None:
    charger = SimEaseeCharger("g", apply_delay=timedelta(seconds=3))
    charger.plug_in(SimCar(capacity_kwh=60, soc_pct=40))
    assert charger.current_a() == 32
    charger.call_service(ServiceCall("easee", "set_charger_dynamic_limit", {"current": 9.7}), T0)
    charger.apply_due(T0 + timedelta(seconds=2))
    assert charger.dynamic_limit_a is None
    charger.apply_due(T0 + timedelta(seconds=3))
    assert charger.dynamic_limit_a == 9
    assert charger.reading().reported_limit_a == 9.0


def test_sim_charger_unplug_clears_limit() -> None:
    charger = SimEaseeCharger("g", dynamic_limit_a=10)
    charger.plug_in(SimCar(capacity_kwh=60, soc_pct=40))
    charger.unplug()
    assert charger.dynamic_limit_a is None
    assert charger.status().value == "disconnected"
