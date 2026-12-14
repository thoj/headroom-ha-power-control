"""Translate control commands into Easee integration actions (C2 to C5).

No Home Assistant imports: the simulator's stand-in charger and the Home Assistant layer
both use this, so they send exactly the same calls.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from .core.model import (
    Command,
    PauseCharger,
    PhaseMode,
    ResumeCharger,
    SetChargerLimit,
    SetChargerPhaseMode,
    SetCircuitLimit,
    SetCircuitOfflineLimit,
)

DOMAIN = "easee"

SET_CHARGER_DYNAMIC_LIMIT = "set_charger_dynamic_limit"
SET_CIRCUIT_DYNAMIC_LIMIT = "set_circuit_dynamic_limit"
SET_CIRCUIT_OFFLINE_LIMIT = "set_circuit_offline_limit"
SET_CHARGER_PHASE_MODE = "set_charger_phase_mode"
ACTION_COMMAND = "action_command"

# easee_hass services.yaml: phase_mode is one of 1_phase, auto_phase and 3_phase.
EASEE_PHASE_MODE = {
    PhaseMode.ONE: "1_phase",
    PhaseMode.THREE: "3_phase",
    PhaseMode.SWITCHABLE: "auto_phase",  # TODO(probe): confirm auto, not 3 phase, switches.
}

# C4: the integration warns against automated use of these. Headroom never calls them.
FORBIDDEN_SERVICES = frozenset({"set_charger_max_limit", "set_circuit_max_limit"})


@dataclass(frozen=True)
class ServiceCall:
    """One Home Assistant action call: ``domain.service`` with its data."""

    domain: str
    service: str
    data: dict[str, Any] = field(default_factory=dict)


def to_service_call(command: Command, charger_id: str) -> ServiceCall:
    """The Easee action for a command.

    U5: the charger dynamic limit carries the control and is sent with no time to live,
    since an expired charger limit is cleared and lets the charger draw more.
    """
    # TODO(probe): confirm whether the action wants charger_id or device_id (step 0, Q1).
    match command:
        case SetChargerLimit(current_a=current):
            return ServiceCall(
                DOMAIN, SET_CHARGER_DYNAMIC_LIMIT, {"charger_id": charger_id, "current": current}
            )
        case PauseCharger():
            return ServiceCall(
                DOMAIN, ACTION_COMMAND, {"charger_id": charger_id, "action_command": "pause"}
            )
        case ResumeCharger():
            return ServiceCall(
                DOMAIN, ACTION_COMMAND, {"charger_id": charger_id, "action_command": "resume"}
            )
        case SetCircuitLimit(currents_a=(p1, p2, p3), ttl_minutes=ttl):
            # U6: the safety net carries a time to live, in minutes; 0 means no expiry.
            data = {"charger_id": charger_id, "current_p1": p1, "current_p2": p2}
            return ServiceCall(
                DOMAIN, SET_CIRCUIT_DYNAMIC_LIMIT, {**data, "current_p3": p3, "time_to_live": ttl}
            )
        case SetCircuitOfflineLimit(currents_a=(p1, p2, p3)):
            data = {"charger_id": charger_id, "current_p1": p1, "current_p2": p2}
            return ServiceCall(DOMAIN, SET_CIRCUIT_OFFLINE_LIMIT, {**data, "current_p3": p3})
        case SetChargerPhaseMode(phase_mode=mode):
            return ServiceCall(
                DOMAIN,
                SET_CHARGER_PHASE_MODE,
                {"charger_id": charger_id, "phase_mode": EASEE_PHASE_MODE[mode]},
            )
    raise TypeError(f"no Easee action for {command!r}")
