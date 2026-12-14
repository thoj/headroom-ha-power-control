"""Simulated switch loads and thermostats (docs/Simulation.md, "Simulated devices").

A switch load draws its rated power while on and while its own cycle wants power, as a
water heater does. A thermostat heats a room that cools toward the outdoor temperature.
Both can be unavailable for a while, and a person can step in at set times.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta

from custom_components.headroom.core.model import LoadReading, ThermostatReading

# Room physics: with the heater off, a room 26 K above outdoors cools 1 K an hour; a
# heater of rated power P adds 3 K an hour per kW. Real rooms vary; this is enough to
# exercise the room floor and the maximum time turned down.
LOSS_K_PER_H_PER_K = 1.0 / 26.0
GAIN_K_PER_H_PER_W = 3.0 / 1000.0
HYSTERESIS_C = 0.2


def _in(windows: list[tuple[datetime, datetime]], now: datetime) -> bool:
    return any(start <= now < end for start, end in windows)


@dataclass
class SimSwitch:
    """One switch load. ``off_by`` records who turned it off: "addon", "person" or None."""

    id: str
    rated_w: float
    has_power_entity: bool = True
    cycle_on: timedelta | None = None  # None: always wants power while on.
    cycle_off: timedelta | None = None
    is_on: bool = True
    off_by: str | None = None
    off_since: datetime | None = None
    unavailable: list[tuple[datetime, datetime]] = field(default_factory=list)
    by_hand: list[tuple[datetime, bool]] = field(default_factory=list)
    start: datetime | None = None

    def wants_power(self, now: datetime) -> bool:
        if self.cycle_on is None or self.cycle_off is None or self.start is None:
            return True
        period = self.cycle_on + self.cycle_off
        return (now - self.start) % period < self.cycle_on

    def power_w(self, now: datetime) -> float:
        return self.rated_w if self.is_on and self.wants_power(now) else 0.0

    def person(self, now: datetime, tick: timedelta) -> None:
        """Apply what a person does in this tick."""
        for at, on in self.by_hand:
            # Switching to the state it is already in changes nothing anyone can see.
            if now <= at < now + tick and on != self.is_on:
                self.is_on = on
                self.off_by = None if on else "person"
                self.off_since = None if on else now

    def turn(self, on: bool, now: datetime) -> None:
        self.is_on = on
        self.off_by = None if on else "addon"
        self.off_since = None if on else now

    def reading(self, now: datetime) -> LoadReading:
        if _in(self.unavailable, now):
            return LoadReading(is_on=None)
        return LoadReading(
            is_on=self.is_on, power_w=self.power_w(now) if self.has_power_entity else None
        )


@dataclass
class SimThermostat:
    """A heater and its room. Heats while the room is below target, with a little hysteresis."""

    id: str
    rated_w: float
    target_c: float = 21.0
    room_c: float = 21.0
    outdoor_c: float = -5.0
    has_power_entity: bool = False
    hvac_mode: str = "heat"
    heating: bool = False
    down_by_addon_since: datetime | None = None
    unavailable: list[tuple[datetime, datetime]] = field(default_factory=list)
    target_by_hand: list[tuple[datetime, float]] = field(default_factory=list)
    mode_by_hand: list[tuple[datetime, str]] = field(default_factory=list)

    def person(self, now: datetime, tick: timedelta) -> None:
        for at, target in self.target_by_hand:
            if now <= at < now + tick:
                self.target_c = target
                self.down_by_addon_since = None
        for at, mode in self.mode_by_hand:
            if now <= at < now + tick:
                self.hvac_mode = mode
                self.down_by_addon_since = None

    def update_heating(self) -> None:
        if self.hvac_mode != "heat":
            self.heating = False
        elif self.room_c < self.target_c - HYSTERESIS_C:
            self.heating = True
        elif self.room_c >= self.target_c + HYSTERESIS_C:
            self.heating = False

    def power_w(self) -> float:
        return self.rated_w if self.heating else 0.0

    def advance(self, tick: timedelta) -> None:
        hours = tick.total_seconds() / 3600.0
        loss = (self.room_c - self.outdoor_c) * LOSS_K_PER_H_PER_K
        self.room_c += (self.power_w() * GAIN_K_PER_H_PER_W - loss) * hours

    def set_target(self, target_c: float, now: datetime, *, by_addon_down: bool) -> None:
        self.target_c = target_c
        if by_addon_down:
            self.down_by_addon_since = self.down_by_addon_since or now
        else:
            self.down_by_addon_since = None

    def reading(self, now: datetime) -> ThermostatReading:
        if _in(self.unavailable, now):
            return ThermostatReading(hvac_mode="unavailable", target_c=None, available=False)
        return ThermostatReading(
            hvac_mode=self.hvac_mode,
            target_c=self.target_c,
            room_c=round(self.room_c, 1),
            heating=self.heating,
            power_w=self.power_w() if self.has_power_entity else None,
        )
