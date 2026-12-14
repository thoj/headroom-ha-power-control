"""A simulated car: battery, charge level and the most current it accepts."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime


@dataclass
class SimCar:
    """A car that charges until it reaches its own target and then stops."""

    capacity_kwh: float
    soc_pct: float
    target_pct: float = 80.0
    max_current_a: int = 32
    phases: int = 3
    efficiency: float = 0.9
    plug_in_at: datetime | None = None
    unplug_at: datetime | None = None
    ready_by: datetime | None = None
    reached_target_at: datetime | None = None
    reports_soc: bool = True  # False: the car is offline, so only assumed charge exists.

    @property
    def full(self) -> bool:
        return self.soc_pct >= self.target_pct

    def add_energy(self, grid_kwh: float, now: datetime) -> None:
        """Add energy drawn from the grid, after charging losses."""
        if self.full or grid_kwh <= 0:
            return
        self.soc_pct = min(
            self.soc_pct + grid_kwh * self.efficiency / self.capacity_kwh * 100.0, 100.0
        )
        if self.full and self.reached_target_at is None:
            self.reached_target_at = now
