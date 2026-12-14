"""The four small interfaces through which the control logic meets the world (R2).

Home Assistant supplies one implementation of each (step 3), and the simulator supplies
another. The controller itself never calls them: the caller reads every device into a
``Readings`` object, runs ``step``, and hands each command to the device it names.
"""

from __future__ import annotations

from typing import Protocol

from .model import ChargerReading, Command, MeterReading


class Meter(Protocol):
    """An import meter, such as an amsleser.no reader (M1 to M4)."""

    def read(self) -> MeterReading | None:
        """The latest values, or None when the meter has never reported."""


class Charger(Protocol):
    """One charging point that can be limited, paused and resumed (C2 to C5)."""

    id: str

    def read(self) -> ChargerReading:
        """The charger's status, power and reported limit."""

    def apply(self, command: Command) -> None:
        """Carry out one command addressed to this charger."""


class Load(Protocol):
    """A switch the addon may turn off and on again. Used from step 2 (L1 to L9)."""

    id: str

    def is_on(self) -> bool:
        """Whether the switch is on."""

    def power_w(self) -> float | None:
        """Measured power, or None when the load has no power entity."""

    def turn_off(self, reason: str) -> None:
        """Shed the load."""

    def turn_on(self, reason: str) -> None:
        """Restore the load."""


class Thermostat(Protocol):
    """A climate entity in heating mode. Used from step 2 (T1 to T11)."""

    id: str

    def target_c(self) -> float | None:
        """The target temperature, or None when unavailable."""

    def room_c(self) -> float | None:
        """The room temperature, or None when unknown."""

    def is_heating(self) -> bool:
        """Whether it is heating right now."""

    def set_target_c(self, target_c: float, reason: str) -> None:
        """Set a new target temperature."""
