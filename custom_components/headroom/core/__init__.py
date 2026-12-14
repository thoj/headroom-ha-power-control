"""Headroom control logic.

Plain Python with no Home Assistant imports (R1), so it can be simulated and tested on
its own (N5). Home Assistant and the simulator both drive it through ``step``.
"""

from .controller import StepResult, step
from .model import (
    BudgetConfig,
    CarConfig,
    CarReading,
    CarView,
    ChargerCommand,
    ChargerConfig,
    ChargerReading,
    ChargerStatus,
    ChargerView,
    CircuitConfig,
    Command,
    ControlConfig,
    ControlMode,
    DeadlineStatus,
    MeterReading,
    Notify,
    PauseCharger,
    PhaseMode,
    Readings,
    ResumeCharger,
    SetChargerLimit,
    Status,
)
from .state import CarState, ChargerState, ControlState

__all__ = [
    "BudgetConfig",
    "CarConfig",
    "CarReading",
    "CarState",
    "CarView",
    "ChargerCommand",
    "ChargerConfig",
    "ChargerReading",
    "ChargerState",
    "ChargerStatus",
    "ChargerView",
    "CircuitConfig",
    "Command",
    "ControlConfig",
    "ControlMode",
    "ControlState",
    "DeadlineStatus",
    "MeterReading",
    "Notify",
    "PauseCharger",
    "PhaseMode",
    "Readings",
    "ResumeCharger",
    "SetChargerLimit",
    "Status",
    "StepResult",
    "step",
]
