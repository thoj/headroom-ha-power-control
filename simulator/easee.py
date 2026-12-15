"""A simulated Easee charger, behaving as Easee documents it.

It accepts the same actions as the Easee integration for Home Assistant, records every
call, rounds limits down to whole amperes, and applies commands after a short delay.
Every charger is on a simulated circuit, which takes the circuit actions; the runner
shares each circuit's limit between its chargers every tick. A change of phases stops
charging for a short while, and a restart clears the limits.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from custom_components.headroom.chargers.calls import ServiceCall
from custom_components.headroom.chargers.easee_actions import (
    ACTION_COMMAND,
    DOMAIN,
    FORBIDDEN_SERVICES,
    SET_CHARGER_DYNAMIC_LIMIT,
    SET_CHARGER_PHASE_MODE,
    SET_CIRCUIT_DYNAMIC_LIMIT,
    SET_CIRCUIT_OFFLINE_LIMIT,
)
from custom_components.headroom.core.charger import watts_per_amp
from custom_components.headroom.core.model import ChargerReading, ChargerStatus

from .car import SimCar
from .circuit import SimCircuit

KNOWN_SERVICES = frozenset(
    {
        SET_CHARGER_DYNAMIC_LIMIT,
        ACTION_COMMAND,
        SET_CIRCUIT_DYNAMIC_LIMIT,
        SET_CIRCUIT_OFFLINE_LIMIT,
        SET_CHARGER_PHASE_MODE,
    }
)

EASEE_MIN_CURRENT_A = 6
RESUME_LIMIT_A = 32  # Easee resumes by setting the dynamic limit to 32 A (probe, 0.0.4).
SERVICE_STOP_A = 4  # Tibber or Easee smart charging stops a charger at 4 A (probe, 0.0.4).
SERVICE_START_A = 20  # ... and starts it at 20 A, the real home's circuit rating.


class ForbiddenActionError(RuntimeError):
    """A maximum limit action was called (C4)."""


@dataclass
class SimEaseeCharger:
    """One simulated Easee charging point."""

    id: str
    phases: int = 3
    voltage: int = 230
    hardware_max_a: int = 32
    apply_delay: timedelta = timedelta(seconds=3)
    dynamic_limit_a: int | None = None
    paused: bool = False
    car: SimCar | None = None
    circuit_cap_a: int | None = None
    circuit: SimCircuit | None = None
    phase_mode: str | None = None  # As set with set_charger_phase_mode.
    reports_current: bool = True
    phase_switch: timedelta = timedelta(seconds=30)  # Charging stops this long on a change.
    offline_until: datetime | None = None
    # Limits only (O1): another service lets the car charge only in these windows. It
    # starts and stops charging through the dynamic limit, as the real chargers showed.
    service_windows: tuple[tuple[datetime, datetime], ...] | None = None
    session_energy_kwh: float = 0.0
    _service_on: bool = True
    _phases_seen: int | None = None
    _switching_until: datetime | None = None
    _switching: bool = False
    _offline_now: bool = False
    calls: list[tuple[datetime, ServiceCall]] = field(default_factory=list)
    _pending: list[tuple[datetime, ServiceCall]] = field(default_factory=list)

    # ------------------------------------------------------------ actions

    def call_service(self, call: ServiceCall, now: datetime) -> None:
        """Receive an action call, as the Easee integration would."""
        if call.service in FORBIDDEN_SERVICES:
            raise ForbiddenActionError(f"{call.domain}.{call.service} must never be called")
        if call.domain != DOMAIN or call.service not in KNOWN_SERVICES:
            raise ValueError(f"unknown action {call.domain}.{call.service}")
        if call.service == SET_CHARGER_DYNAMIC_LIMIT and call.data.get("time_to_live"):
            # U5: an expired charger limit is cleared, letting the charger draw more.
            raise ValueError("the charger dynamic limit must be sent with no time to live")
        if self.offline(now):
            return  # Lost: the call does not reach the charger.
        self.calls.append((now, call))
        self._pending.append((now + self.apply_delay, call))

    def apply_due(self, now: datetime) -> None:
        """Carry out the calls whose delay has run out."""
        due = [c for at, c in self._pending if at <= now]
        self._pending = [(at, c) for at, c in self._pending if at > now]
        for call in due:
            if call.service == SET_CHARGER_DYNAMIC_LIMIT:
                self.dynamic_limit_a = math.floor(float(call.data["current"]))
            elif call.service == SET_CHARGER_PHASE_MODE:
                self.phase_mode = str(call.data["phase_mode"])
            elif call.service in (SET_CIRCUIT_DYNAMIC_LIMIT, SET_CIRCUIT_OFFLINE_LIMIT):
                assert self.circuit is not None
                currents = (
                    math.floor(float(call.data["current_p1"])),
                    math.floor(float(call.data["current_p2"])),
                    math.floor(float(call.data["current_p3"])),
                )
                if call.service == SET_CIRCUIT_OFFLINE_LIMIT:
                    self.circuit.set_offline(currents)
                else:
                    self.circuit.set_dynamic(currents, int(call.data["time_to_live"]), now)
            elif call.data["action_command"] == "pause":
                self.paused = True
                self.dynamic_limit_a = 0  # A pause is a 0 A dynamic limit (probe, 0.0.4).
            elif call.data["action_command"] == "resume":
                self.paused = False
                self.dynamic_limit_a = RESUME_LIMIT_A

    # ------------------------------------------------------------ faults

    def offline(self, now: datetime) -> bool:
        return self.offline_until is not None and now < self.offline_until

    def restart(self, now: datetime, down_for: timedelta) -> None:
        """A reboot: off line for a while, charger limit cleared, circuit limit at 40 A."""
        self.offline_until = now + down_for
        self.dynamic_limit_a = None
        self.paused = False
        self._pending.clear()
        if self.circuit is not None:
            self.circuit.restart()

    def update(self, now: datetime) -> None:
        """Once a tick: a change of phases while charging stops it for a while."""
        self._offline_now = self.offline(now)
        windows = self.service_windows
        was_on = self._service_on
        self._service_on = windows is None or any(a <= now < b for a, b in windows)
        if self.car is not None and self._service_on != was_on and not self._offline_now:
            self.dynamic_limit_a = SERVICE_START_A if self._service_on else SERVICE_STOP_A
        phases = self.phases_in_use
        if self._phases_seen is not None and phases != self._phases_seen and self.desired_a():
            self._switching_until = now + self.phase_switch
        self._phases_seen = phases
        self._switching = self._switching_until is not None and now < self._switching_until

    # ------------------------------------------------------------ cable

    def plug_in(self, car: SimCar) -> None:
        self.car = car
        self.session_energy_kwh = 0.0
        if not self._service_on:  # The other service holds it until its window.
            self.dynamic_limit_a = SERVICE_STOP_A

    def unplug(self) -> None:
        """Unplugging clears the charger dynamic limit, as Easee documents."""
        self.car = None
        self.dynamic_limit_a = None
        self.paused = False

    # ------------------------------------------------------------ physics

    @property
    def phases_in_use(self) -> int:
        phases = self.phases
        if self.circuit is not None:
            phases = min(phases, self.circuit.phases)
        if self.car is None:
            return phases
        return min(phases, self.car.phases)

    def desired_a(self) -> int:
        """The current the car would draw with no circuit in the way."""
        if self.car is None or self.car.full or self.paused:
            return 0
        if self._offline_now:
            return 0
        limit = self.hardware_max_a if self.dynamic_limit_a is None else self.dynamic_limit_a
        if limit < EASEE_MIN_CURRENT_A:
            return 0
        return min(limit, self.hardware_max_a, self.car.max_current_a)

    def current_a(self) -> int:
        if self._switching:
            return 0
        desired = self.desired_a()
        if self.circuit_cap_a is None:
            return desired
        capped = min(desired, self.circuit_cap_a)
        return capped if capped >= EASEE_MIN_CURRENT_A else 0

    def power_w(self) -> float:
        return self.current_a() * watts_per_amp(self.phases_in_use, self.voltage)

    def status(self) -> ChargerStatus:
        if self.car is None:
            return ChargerStatus.DISCONNECTED
        if self.car.full:
            return ChargerStatus.DONE
        if self.paused:
            # Easee has no paused status; after a pause it reports awaiting start.
            return ChargerStatus.CONNECTED
        if self.current_a() > 0:
            return ChargerStatus.CHARGING
        return ChargerStatus.CONNECTED

    def reading(self) -> ChargerReading:
        if self._offline_now:
            return ChargerReading(status=ChargerStatus.UNAVAILABLE, online=False)
        return ChargerReading(
            status=self.status(),
            power_w=self.power_w(),
            reported_limit_a=None if self.dynamic_limit_a is None else float(self.dynamic_limit_a),
            session_energy_kwh=self.session_energy_kwh if self.car is not None else None,
            current_a=float(self.current_a()) if self.reports_current else None,
        )
