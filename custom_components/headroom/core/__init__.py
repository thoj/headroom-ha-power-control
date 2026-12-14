"""Headroom control logic.

Plain Python with no Home Assistant imports (R1), so it can be simulated and tested on
its own (N5). Home Assistant and the simulator both drive it through ``step``.
"""

from .controller import StepResult, step
from .model import (
    BudgetConfig,
    ChargerConfig,
    ChargerReading,
    ChargerStatus,
    Command,
    ControlConfig,
    ControlMode,
    MeterReading,
    PauseCharger,
    PhaseMode,
    Readings,
    ResumeCharger,
    SetChargerLimit,
    Status,
)
from .state import ChargerState, ControlState

__all__ = [
    "BudgetConfig",
    "ChargerConfig",
    "ChargerReading",
    "ChargerState",
    "ChargerStatus",
    "Command",
    "ControlConfig",
    "ControlMode",
    "ControlState",
    "MeterReading",
    "PauseCharger",
    "PhaseMode",
    "Readings",
    "ResumeCharger",
    "SetChargerLimit",
    "Status",
    "StepResult",
    "step",
]
