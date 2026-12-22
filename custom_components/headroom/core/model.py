"""Plain data types for the control logic: configuration, readings and commands.

Everything here is frozen and free of Home Assistant (R1). Times are timezone-aware
datetimes passed in by the caller (R3).
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime, time, timedelta
from enum import StrEnum
from itertools import pairwise

from .const import (
    DEFAULT_ASSUMED_SOC_PCT,
    DEFAULT_CIRCUIT_TTL,
    DEFAULT_EFFICIENCY,
    DEFAULT_LOAD_MAX_OFF,
    DEFAULT_LOAD_MIN_OFF,
    DEFAULT_LOAD_MIN_ON,
    DEFAULT_LOWEST_ROOM_C,
    DEFAULT_MAX_CURRENT_A,
    DEFAULT_MAX_DOWN,
    DEFAULT_MIN_NORMAL,
    DEFAULT_MIN_UPDATE_INTERVAL,
    DEFAULT_READY_BY,
    DEFAULT_SAFETY_MARGIN_KWH,
    DEFAULT_TARGET_SOC_PCT,
    DEFAULT_TARIFF_STEPS_KWH,
    DEFAULT_TURN_DOWN_C,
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
    SWITCHABLE = "switchable"  # Moved between 1 and 3 phases by the circuit limit (C8).


class ControlMode(StrEnum):
    """How much of a charger the addon controls (O1)."""

    FULL = "full control"
    LIMITS_ONLY = "limits only"  # Another service starts and stops charging (O1 to O11).


class Stop(StrEnum):
    """How the addon stops a charger when less than its minimum is available (C12, G4)."""

    PAUSE = "pause"  # Pause and resume commands (C5).
    ZERO = "zero"  # A 0 A limit (O6), for limits-only chargers and those with no pause.
    HOLD = "hold"  # It cannot be stopped: it holds its minimum current.


@dataclass(frozen=True)
class ChargerTraits:
    """What a charger type can do (G1). The defaults are an Easee charger's.

    ``limit_after_resume_a`` is the limit a resume leaves (Easee: 32 A, C5), and
    ``limit_while_paused_a`` the one a pause shows (Easee: 0 A); None leaves it unchanged.
    ``circuit_limit`` is a per-phase circuit limit with a time to live: the safety net, the
    offline limit and phase switching (U6 to U10, C8). ``sets_phase_mode`` writes the phase
    mode at setup (C7).
    """

    can_pause: bool = True
    zero_stops: bool = True
    limit_after_resume_a: int | None = 32
    limit_while_paused_a: int | None = 0
    circuit_limit: bool = True
    sets_phase_mode: bool = True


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
    """Hour budget settings (B1 to B5, B9).

    ``hour_budget_kwh`` is the static budget. With ``dynamic`` on, the budget rises to the
    upper limit of the month's tariff step (B5), never past ``ceiling_kwh`` (B9).
    """

    hour_budget_kwh: float
    safety_margin_kwh: float = DEFAULT_SAFETY_MARGIN_KWH
    window: timedelta = DEFAULT_WINDOW
    dynamic: bool = False
    tariff_steps_kwh: tuple[float, ...] = DEFAULT_TARIFF_STEPS_KWH
    ceiling_kwh: float | None = None

    def __post_init__(self) -> None:
        if self.hour_budget_kwh <= 0:
            raise ValueError("hour budget must be above 0 kWh")
        steps = self.tariff_steps_kwh
        if not steps or steps[0] <= 0 or any(b <= a for a, b in pairwise(steps)):
            raise ValueError("tariff steps must be rising limits above 0 kWh")
        if self.ceiling_kwh is not None and self.ceiling_kwh < self.hour_budget_kwh:
            raise ValueError("the dynamic budget ceiling cannot be below the hour budget")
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
    traits: ChargerTraits = ChargerTraits()

    def __post_init__(self) -> None:
        if self.phase_mode is PhaseMode.SWITCHABLE and not self.traits.circuit_limit:
            raise ValueError(f"{self.name}: this charger type cannot switch phases")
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

    @property
    def stop(self) -> Stop:
        """G4: pause when it can and the addon starts and stops it, else 0 A, else hold."""
        if self.control_mode is ControlMode.FULL and self.traits.can_pause:
            return Stop.PAUSE
        return Stop.ZERO if self.traits.zero_stops else Stop.HOLD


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
class LoadConfig:
    """One sheddable switch (requirements, load settings table).

    ``shed_order`` is shared with thermostats (T5): 1 is shed first.
    """

    id: str
    name: str
    rated_power_w: float
    shed_order: int = 1
    min_off: timedelta = DEFAULT_LOAD_MIN_OFF
    max_off: timedelta = DEFAULT_LOAD_MAX_OFF
    min_on: timedelta = DEFAULT_LOAD_MIN_ON

    def __post_init__(self) -> None:
        if self.rated_power_w <= 0:
            raise ValueError(f"{self.name}: rated power must be above 0 W")
        if self.shed_order < 1:
            raise ValueError(f"{self.name}: shed order starts at 1")
        if not timedelta(0) <= self.min_off <= self.max_off:
            raise ValueError(f"{self.name}: minimum off time is above the maximum")


@dataclass(frozen=True)
class ThermostatConfig:
    """One thermostat in heating mode (requirements, thermostat settings table).

    Turned down by ``turn_down_c`` degrees, or to ``setback_c`` when that is set (T2).
    """

    id: str
    name: str
    rated_power_w: float
    shed_order: int = 1
    turn_down_c: float = DEFAULT_TURN_DOWN_C
    setback_c: float | None = None
    lowest_room_c: float = DEFAULT_LOWEST_ROOM_C
    max_down: timedelta = DEFAULT_MAX_DOWN
    min_normal: timedelta = DEFAULT_MIN_NORMAL

    def __post_init__(self) -> None:
        if self.rated_power_w <= 0:
            raise ValueError(f"{self.name}: rated power must be above 0 W")
        if self.shed_order < 1:
            raise ValueError(f"{self.name}: shed order starts at 1")
        if not 1 <= self.turn_down_c <= 10:
            raise ValueError(f"{self.name}: turn down by 1 to 10 °C")


@dataclass(frozen=True)
class ControlConfig:
    """Everything the controller needs to know about the install."""

    budget: BudgetConfig
    chargers: tuple[ChargerConfig, ...] = ()
    circuits: tuple[CircuitConfig, ...] = ()
    cars: tuple[CarConfig, ...] = ()
    at_risk_first: bool = True  # S10, can be turned off.
    loads: tuple[LoadConfig, ...] = ()
    thermostats: tuple[ThermostatConfig, ...] = ()
    shed_after_pause: bool = False  # K9: shed loads only after chargers are paused.
    min_update_interval: timedelta = DEFAULT_MIN_UPDATE_INTERVAL
    increase_hold: timedelta = INCREASE_HOLD
    no_raise_tail: timedelta = NO_RAISE_TAIL
    min_pause: timedelta = MIN_PAUSE
    meter_timeout: timedelta = METER_TIMEOUT
    readback_wait: timedelta = READBACK_WAIT
    safety_net: bool = True  # U10: the circuit limit with a time to live; can be turned off.
    circuit_ttl: timedelta = DEFAULT_CIRCUIT_TTL  # U6
    offline_limit_a: int | None = None  # U7: None means the chargers' minimum current.

    def __post_init__(self) -> None:
        for kind, ids in (
            ("charger", [c.id for c in self.chargers]),
            ("circuit", [c.id for c in self.circuits]),
            ("car", [c.id for c in self.cars]),
            ("load and thermostat", [x.id for x in self.loads] + [t.id for t in self.thermostats]),
        ):
            if len(ids) != len(set(ids)):
                raise ValueError(f"{kind} ids must be unique")
        circuits = {c.id for c in self.circuits}
        cars = {c.id for c in self.cars}
        linked: set[str] = set()
        for charger in self.chargers:
            if charger.circuit_id is not None and charger.circuit_id not in circuits:
                raise ValueError(f"{charger.name}: unknown circuit {charger.circuit_id}")
            if charger.circuit_id is not None and not charger.traits.circuit_limit:
                raise ValueError(f"{charger.name}: this charger type has no circuit limit")
            if charger.car_id is not None:
                if charger.car_id not in cars:
                    raise ValueError(f"{charger.name}: unknown car {charger.car_id}")
                if charger.car_id in linked:
                    raise ValueError(f"car {charger.car_id} is linked to two chargers")
                linked.add(charger.car_id)
        for circuit in self.circuits:
            modes = {c.phase_mode is PhaseMode.SWITCHABLE for c in self.chargers_on(circuit.id)}
            if len(modes) > 1:  # C8: the circuit limit selects the phases of all of them.
                raise ValueError(
                    f"circuit {circuit.id}: all chargers on a circuit must be switchable, or none"
                )
        if self.circuit_ttl < timedelta(minutes=2) or self.circuit_ttl % timedelta(minutes=1):
            raise ValueError("the circuit time to live must be whole minutes, at least 2")

    @property
    def ttl_minute(self) -> timedelta:
        """N9, U6: how long one minute of the circuit time to live lasts.

        A real minute with the normal one hour window. The short window of the level 4 tests
        shortens it in step, so the stand-in charger can let a safety net run out within the
        test while the addon still sends the same number of minutes.
        """
        return timedelta(minutes=1) * (self.budget.window / timedelta(hours=1))

    def chargers_on(self, circuit_id: str) -> tuple[ChargerConfig, ...]:
        """The chargers on one circuit, in the order added."""
        return tuple(c for c in self.chargers if c.circuit_id == circuit_id)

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
    month_threshold_kwh: float | None = None  # B6: the reader's current step limit.
    month_peaks_kwh: tuple[float, ...] | None = None  # The reader's three month peaks.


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
    current_a: float | None = None  # The highest phase current, when the charger reports it.
    reason: str | None = None  # S13: why the charger offers no current, when it says.
    smart_charging: bool | None = None  # C19: the charger's own smart charging; None unknown.
    power_changed_at: datetime | None = None  # K2: when power last changed, if known.
    # N8: in dry run, the reading as the charger really gave it, before as_obeyed.
    real: ChargerReading | None = None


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
class LoadReading:
    """One switch. ``is_on`` is None while the switch is unavailable (L9).

    ``power_w`` is None when the load has no power entity.
    """

    is_on: bool | None
    power_w: float | None = None
    power_changed_at: datetime | None = None  # K2: when its draw last changed, if known.


@dataclass(frozen=True)
class ThermostatReading:
    """One climate entity.

    ``heating`` is what the entity reports as its action, None if it reports none (T4).
    ``power_w`` is None when the thermostat has no power entity. ``available`` is False
    while the entity is unavailable (T11).
    """

    hvac_mode: str
    target_c: float | None
    room_c: float | None = None
    heating: bool | None = None
    power_w: float | None = None
    available: bool = True
    power_changed_at: datetime | None = None  # K2: when its draw last changed, if known.


@dataclass(frozen=True)
class Readings:
    """Everything one control step reads (R4)."""

    now: datetime
    meter: MeterReading | None
    chargers: Mapping[str, ChargerReading] = field(default_factory=dict)
    cars: Mapping[str, CarReading] = field(default_factory=dict)
    loads: Mapping[str, LoadReading] = field(default_factory=dict)
    thermostats: Mapping[str, ThermostatReading] = field(default_factory=dict)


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


@dataclass(frozen=True)
class TurnOffLoad:
    """Turn a sheddable switch off (L1)."""

    load_id: str
    reason: str


@dataclass(frozen=True)
class TurnOnLoad:
    """Turn back on a switch the addon turned off (L6)."""

    load_id: str
    reason: str


@dataclass(frozen=True)
class SetThermostat:
    """Set a thermostat's target temperature (T2, T3). Its mode is never changed."""

    thermostat_id: str
    target_c: float
    reason: str


@dataclass(frozen=True)
class SetCircuitLimit:
    """Set the circuit dynamic limit per phase, through one charger on the circuit (U6, C8).

    ``ttl_minutes`` 0 means no expiry. Phases 2 and 3 at 0 A put the circuit on 1 phase.
    ``routine`` marks a renewal that changes nothing: it is not the last action, and once sent
    it is kept apart from the reason log (N4).
    """

    circuit_id: str
    charger_id: str
    currents_a: tuple[int, int, int]
    ttl_minutes: int
    reason: str
    routine: bool = False


@dataclass(frozen=True)
class SetCircuitOfflineLimit:
    """Set once at setup: the circuit current when the limit expires or contact is lost (U7)."""

    circuit_id: str
    charger_id: str
    currents_a: tuple[int, int, int]
    reason: str


@dataclass(frozen=True)
class SetChargerPhaseMode:
    """Set once at setup: the charger's phase mode (C7). Switchable chargers use auto."""

    charger_id: str
    phase_mode: PhaseMode
    reason: str


ChargerCommand = SetChargerLimit | PauseCharger | ResumeCharger
SheddingCommand = TurnOffLoad | TurnOnLoad | SetThermostat
SetupCommand = SetCircuitOfflineLimit | SetChargerPhaseMode
Command = (
    SetChargerLimit
    | PauseCharger
    | ResumeCharger
    | Notify
    | TurnOffLoad
    | TurnOnLoad
    | SetThermostat
    | SetCircuitLimit
    | SetCircuitOfflineLimit
    | SetChargerPhaseMode
)


@dataclass(frozen=True)
class ChargerView:
    """One charger as the entities show it (E, for each charger)."""

    state: str  # charging, limited, paused, waiting, done, idle, excluded or off
    allocated_a: int
    phases: int = 3
    charge_now: bool = False  # C18
    excluded: bool = False  # C18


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
class LoadView:
    """One load or thermostat as the entities show it.

    ``state`` is normal, shed (turned off or down by the addon), protected (back on for
    its minimum time), hands off (changed by a person this hour) or skipped (unavailable,
    off, or not heating). ``restore_target_c`` is the target a thermostat gets back.
    """

    state: str
    restore_target_c: float | None = None


@dataclass(frozen=True)
class MonthBudget:
    """The effective hour budget and where it came from (B4 to B10).

    ``average_kwh`` is the month's three-peak average, ``step_limit_kwh`` the upper limit of
    the step it is in, and ``peaks_kwh`` the peaks behind it, highest first. ``source`` is
    static, own (the addon's stored hourly totals) or meter (the reader's month values).
    """

    budget_kwh: float
    source: str = "static"
    average_kwh: float | None = None
    step_limit_kwh: float | None = None
    peaks_kwh: tuple[float, ...] = ()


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
    loads: Mapping[str, LoadView] = field(default_factory=dict)
    thermostats: Mapping[str, LoadView] = field(default_factory=dict)
    month: MonthBudget | None = None
    enabled: bool = True  # K8: the master switch.
