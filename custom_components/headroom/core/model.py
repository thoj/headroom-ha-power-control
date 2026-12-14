"""Plain data types for the control logic: configuration, readings and commands.

Everything here is frozen and free of Home Assistant (R1). Times are timezone-aware
datetimes passed in by the caller (R3).
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime, time, timedelta
from enum import StrEnum

from .const import (
    DEFAULT_ASSUMED_SOC_PCT,
    DEFAULT_EFFICIENCY,
    DEFAULT_MAX_CURRENT_A,
    DEFAULT_MIN_UPDATE_INTERVAL,
    DEFAULT_READY_BY,
    DEFAULT_SAFETY_MARGIN_KWH,
    DEFAULT_TARGET_SOC_PCT,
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


class DeadlineStatus(StrEnum):
    """Whether a car will reach its target by its ready-by time (S9)."""

    NO_PLAN = "no plan"  # No car connected, or no car linked.
    ON_TRACK = "on track"
    AT_RISK = "at risk"
    WILL_MISS = "will miss"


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
    circuit_id: str | None = None
    car_id: str | None = None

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
class CircuitConfig:
    """One Easee circuit. Chargers on it share its rated current per phase.

    Easee clamps the chargers on a circuit to its rating, so headroom handed out above it
    would go unused (probe, 2026-12-14: two chargers on one 20 A circuit).
    """

    id: str
    rated_current_a: float

    def __post_init__(self) -> None:
        if self.rated_current_a < MIN_CURRENT_A:
            raise ValueError(f"circuit {self.id}: rating is below {MIN_CURRENT_A} A")


@dataclass(frozen=True)
class CarConfig:
    """Settings for one car (requirements, car settings table)."""

    id: str
    name: str
    capacity_kwh: float
    assumed_soc_pct: float = DEFAULT_ASSUMED_SOC_PCT
    target_pct: float = DEFAULT_TARGET_SOC_PCT
    ready_by: time = DEFAULT_READY_BY
    efficiency: float = DEFAULT_EFFICIENCY
    not_before: time | None = None  # S12; None starts charging at plug-in.

    def __post_init__(self) -> None:
        if self.capacity_kwh <= 0:
            raise ValueError(f"{self.name}: battery capacity must be above 0 kWh")
        if not 0 <= self.assumed_soc_pct <= 100:
            raise ValueError(f"{self.name}: assumed state of charge must be 0 to 100 %")
        if not 50 <= self.target_pct <= 100:
            raise ValueError(f"{self.name}: target charge must be 50 to 100 %")
        if not 0.7 <= self.efficiency <= 1.0:
            raise ValueError(f"{self.name}: charging efficiency must be 70 to 100 %")


@dataclass(frozen=True)
class ControlConfig:
    """Everything the controller needs to know about the install."""

    budget: BudgetConfig
    chargers: tuple[ChargerConfig, ...] = ()
    circuits: tuple[CircuitConfig, ...] = ()
    cars: tuple[CarConfig, ...] = ()
    at_risk_first: bool = True  # S10, can be turned off.
    min_update_interval: timedelta = DEFAULT_MIN_UPDATE_INTERVAL
    increase_hold: timedelta = INCREASE_HOLD
    no_raise_tail: timedelta = NO_RAISE_TAIL
    min_pause: timedelta = MIN_PAUSE
    meter_timeout: timedelta = METER_TIMEOUT
    readback_wait: timedelta = READBACK_WAIT

    def __post_init__(self) -> None:
        for kind, ids in (
            ("charger", [c.id for c in self.chargers]),
            ("circuit", [c.id for c in self.circuits]),
            ("car", [c.id for c in self.cars]),
        ):
            if len(ids) != len(set(ids)):
                raise ValueError(f"{kind} ids must be unique")
        circuits = {c.id for c in self.circuits}
        cars = {c.id for c in self.cars}
        linked: set[str] = set()
        for charger in self.chargers:
            if charger.control_mode is not ControlMode.FULL:
                raise ValueError(f"{charger.name}: limits-only mode arrives later in step 2")
            if charger.circuit_id is not None and charger.circuit_id not in circuits:
                raise ValueError(f"{charger.name}: unknown circuit {charger.circuit_id}")
            if charger.car_id is not None:
                if charger.car_id not in cars:
                    raise ValueError(f"{charger.name}: unknown car {charger.car_id}")
                if charger.car_id in linked:
                    raise ValueError(f"car {charger.car_id} is linked to two chargers")
                linked.add(charger.car_id)

    def charger(self, charger_id: str) -> ChargerConfig:
        """Look up one charger's settings."""
        for charger in self.chargers:
            if charger.id == charger_id:
                return charger
        raise KeyError(charger_id)

    def circuit(self, circuit_id: str) -> CircuitConfig:
        """Look up one circuit."""
        for circuit in self.circuits:
            if circuit.id == circuit_id:
                return circuit
        raise KeyError(circuit_id)

    def car(self, car_id: str) -> CarConfig:
        """Look up one car's settings."""
        for car in self.cars:
            if car.id == car_id:
                return car
        raise KeyError(car_id)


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
    session_energy_kwh: float | None = None  # S5; None when the charger reports none.


@dataclass(frozen=True)
class CarReading:
    """The latest values for one car.

    ``soc_pct`` comes from the car's state of charge entity, if it has one (S2).
    ``assumed_set_pct`` and ``assumed_set_at`` are the last value the user or an automation
    wrote to the assumed state of charge entity (S4).
    """

    soc_pct: float | None = None
    soc_updated_at: datetime | None = None
    assumed_set_pct: float | None = None
    assumed_set_at: datetime | None = None


@dataclass(frozen=True)
class Readings:
    """Everything one control step reads (R4)."""

    now: datetime
    meter: MeterReading | None
    chargers: Mapping[str, ChargerReading] = field(default_factory=dict)
    cars: Mapping[str, CarReading] = field(default_factory=dict)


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


@dataclass(frozen=True)
class Notify:
    """Send the user a notification (S11). ``reason`` is the message."""

    reason: str


ChargerCommand = SetChargerLimit | PauseCharger | ResumeCharger
Command = SetChargerLimit | PauseCharger | ResumeCharger | Notify


@dataclass(frozen=True)
class ChargerView:
    """One charger as the entities show it (E, for each charger)."""

    state: str  # charging, limited, paused, waiting, done or idle
    allocated_a: int


@dataclass(frozen=True)
class CarView:
    """One car as the entities show it (E, for each car; S11)."""

    soc_pct: float | None
    soc_is_real: bool
    energy_needed_kwh: float
    finish_at: datetime | None
    deadline: DeadlineStatus
    ready_by: datetime | None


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
    chargers: Mapping[str, ChargerView] = field(default_factory=dict)
    cars: Mapping[str, CarView] = field(default_factory=dict)
