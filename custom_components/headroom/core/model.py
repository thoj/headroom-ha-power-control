"""Plain data types for the control logic: configuration, readings and commands.

Everything here is frozen and free of Home Assistant (R1). Times are timezone-aware
datetimes passed in by the caller (R3).
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from enum import StrEnum

from .const import (
    DEFAULT_MAX_CURRENT_A,
    DEFAULT_MIN_UPDATE_INTERVAL,
    DEFAULT_SAFETY_MARGIN_KWH,
    DEFAULT_WINDOW,
    INCREASE_HOLD,
    MAX_CURRENT_A,
    METER_TIMEOUT,
    MIN_CURRENT_A,
    MIN_PAUSE,
    NO_RAISE_TAIL,
    READBACK_WAIT,
)


class PhaseMode(StrEnum):
    """Phase mode of one charger (C6)."""

    ONE = "1 phase"
    THREE = "3 phase"
    SWITCHABLE = "switchable"  # Phase switching (C8 to C10) arrives in step 2.


class ControlMode(StrEnum):
    """How much of a charger the addon controls (O1)."""

    FULL = "full control"
    LIMITS_ONLY = "limits only"  # Arrives in step 2.


class ChargerStatus(StrEnum):
    """Charger state as the charger's status entity reports it."""

    DISCONNECTED = "disconnected"
    CONNECTED = "connected"  # Car connected, not drawing (awaiting start).
    CHARGING = "charging"
    PAUSED = "paused"
    DONE = "done"
    UNAVAILABLE = "unavailable"


# ---------------------------------------------------------------- configuration


@dataclass(frozen=True)
class BudgetConfig:
    """Hour budget settings (B1 to B3)."""

    hour_budget_kwh: float
    safety_margin_kwh: float = DEFAULT_SAFETY_MARGIN_KWH
    window: timedelta = DEFAULT_WINDOW

    def __post_init__(self) -> None:
        if self.hour_budget_kwh <= 0:
            raise ValueError("hour budget must be above 0 kWh")
        if self.safety_margin_kwh < 0:
            raise ValueError("safety margin cannot be negative")
        if (
            self.window <= timedelta(0)
            or self.window % timedelta(minutes=1)
            or timedelta(days=1) % self.window
        ):
            raise ValueError("window must be whole minutes that divide a day evenly")

    @property
    def usable_kwh(self) -> float:
        """Budget minus the safety margin: the figure every comparison uses (B3)."""
        return self.hour_budget_kwh - self.safety_margin_kwh


@dataclass(frozen=True)
class ChargerConfig:
    """Settings for one charger (requirements, charger settings table)."""

    id: str
    name: str
    phase_mode: PhaseMode = PhaseMode.THREE
    voltage: int = 230
    min_current_a: int = MIN_CURRENT_A
    max_current_a: int = DEFAULT_MAX_CURRENT_A
    priority: int = 1
    control_mode: ControlMode = ControlMode.FULL

    def __post_init__(self) -> None:
        if self.voltage not in (230, 400):
            raise ValueError(f"{self.name}: line voltage must be 230 or 400 V")
        for value in (self.min_current_a, self.max_current_a):
            if not MIN_CURRENT_A <= value <= MAX_CURRENT_A:
                raise ValueError(
                    f"{self.name}: current must be {MIN_CURRENT_A} to {MAX_CURRENT_A} A"
                )
        if self.min_current_a > self.max_current_a:
            raise ValueError(f"{self.name}: minimum current is above maximum current")
        if self.priority < 1:
            raise ValueError(f"{self.name}: priority starts at 1")


@dataclass(frozen=True)
class ControlConfig:
    """Everything the controller needs to know about the install."""

    budget: BudgetConfig
    chargers: tuple[ChargerConfig, ...] = ()
    min_update_interval: timedelta = DEFAULT_MIN_UPDATE_INTERVAL
    increase_hold: timedelta = INCREASE_HOLD
    no_raise_tail: timedelta = NO_RAISE_TAIL
    min_pause: timedelta = MIN_PAUSE
    meter_timeout: timedelta = METER_TIMEOUT
    readback_wait: timedelta = READBACK_WAIT

    def __post_init__(self) -> None:
        ids = [c.id for c in self.chargers]
        if len(ids) != len(set(ids)):
            raise ValueError("charger ids must be unique")
        for charger in self.chargers:
            if charger.control_mode is not ControlMode.FULL:
                raise ValueError(f"{charger.name}: limits-only mode arrives in step 2")

    def charger(self, charger_id: str) -> ChargerConfig:
        """Look up one charger's settings."""
        for charger in self.chargers:
            if charger.id == charger_id:
                return charger
        raise KeyError(charger_id)


# ---------------------------------------------------------------- readings


@dataclass(frozen=True)
class MeterReading:
    """The latest meter values (M1 to M4). ``updated_at`` is when power last changed."""

    power_w: float
    updated_at: datetime
    hour_import_kwh: float | None = None


@dataclass(frozen=True)
class ChargerReading:
    """The latest values for one charger.

    ``reported_limit_a`` is the dynamic limit the charger reports, or None when it reports
    no limit (the charger may then draw up to its hardware maximum).
    """

    status: ChargerStatus
    power_w: float = 0.0
    reported_limit_a: float | None = None
    online: bool = True


@dataclass(frozen=True)
class Readings:
    """Everything one control step reads (R4)."""

    now: datetime
    meter: MeterReading | None
    chargers: Mapping[str, ChargerReading] = field(default_factory=dict)


# ---------------------------------------------------------------- commands


@dataclass(frozen=True)
class SetChargerLimit:
    """Set a charger's dynamic current limit (C3). ``urgent`` marks a budget reduction (U3)."""

    charger_id: str
    current_a: int
    reason: str
    urgent: bool = False


@dataclass(frozen=True)
class PauseCharger:
    """Pause charging (C5)."""

    charger_id: str
    reason: str


@dataclass(frozen=True)
class ResumeCharger:
    """Resume charging the addon paused (C5)."""

    charger_id: str
    reason: str


Command = SetChargerLimit | PauseCharger | ResumeCharger


@dataclass(frozen=True)
class Status:
    """What the control saw in one step, for entities, the log and the simulator."""

    window_start: datetime
    window_end: datetime
    energy_kwh: float
    projected_kwh: float
    budget_kwh: float
    headroom_kwh: float
    headroom_w: float
    house_w: float
    safe_mode: bool
