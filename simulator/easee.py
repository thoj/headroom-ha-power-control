"""A simulated Easee charger, behaving as Easee documents it.

It accepts the same actions as the Easee integration for Home Assistant, records every
call, rounds limits down to whole amperes, and applies commands after a short delay.
Chargers on one circuit share its rating: the runner sets ``circuit_cap_a`` every tick.
The circuit limit with time to live, the offline limit and phase switching come later.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from custom_components.headroom.core.charger import watts_per_amp
from custom_components.headroom.core.model import ChargerReading, ChargerStatus
from custom_components.headroom.easee import (
    ACTION_COMMAND,
    DOMAIN,
    FORBIDDEN_SERVICES,
    SET_CHARGER_DYNAMIC_LIMIT,
    ServiceCall,
)

from .car import SimCar

EASEE_MIN_CURRENT_A = 6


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
    session_energy_kwh: float = 0.0
    calls: list[tuple[datetime, ServiceCall]] = field(default_factory=list)
    _pending: list[tuple[datetime, ServiceCall]] = field(default_factory=list)

    # ------------------------------------------------------------ actions

    def call_service(self, call: ServiceCall, now: datetime) -> None:
        """Receive an action call, as the Easee integration would."""
        if call.service in FORBIDDEN_SERVICES:
            raise ForbiddenActionError(f"{call.domain}.{call.service} must never be called")
        if call.domain != DOMAIN or call.service not in (SET_CHARGER_DYNAMIC_LIMIT, ACTION_COMMAND):
            raise ValueError(f"unknown action {call.domain}.{call.service}")
        self.calls.append((now, call))
        self._pending.append((now + self.apply_delay, call))

    def apply_due(self, now: datetime) -> None:
        """Carry out the calls whose delay has run out."""
        due = [c for at, c in self._pending if at <= now]
        self._pending = [(at, c) for at, c in self._pending if at > now]
        for call in due:
            if call.service == SET_CHARGER_DYNAMIC_LIMIT:
                self.dynamic_limit_a = math.floor(float(call.data["current"]))
            elif call.data["action_command"] == "pause":
                self.paused = True
            elif call.data["action_command"] == "resume":
                self.paused = False

    # ------------------------------------------------------------ cable

    def plug_in(self, car: SimCar) -> None:
        self.car = car
        self.session_energy_kwh = 0.0

    def unplug(self) -> None:
        """Unplugging clears the charger dynamic limit, as Easee documents."""
        self.car = None
        self.dynamic_limit_a = None
        self.paused = False

    # ------------------------------------------------------------ physics

    @property
    def phases_in_use(self) -> int:
        if self.car is None:
            return self.phases
        return min(self.phases, self.car.phases)

    def desired_a(self) -> int:
        """The current the car would draw with no circuit in the way."""
        if self.car is None or self.car.full or self.paused:
            return 0
        limit = self.hardware_max_a if self.dynamic_limit_a is None else self.dynamic_limit_a
        if limit < EASEE_MIN_CURRENT_A:
            return 0
        return min(limit, self.hardware_max_a, self.car.max_current_a)

    def current_a(self) -> int:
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
        return ChargerReading(
            status=self.status(),
            power_w=self.power_w(),
            reported_limit_a=None if self.dynamic_limit_a is None else float(self.dynamic_limit_a),
            session_energy_kwh=self.session_energy_kwh if self.car is not None else None,
        )
