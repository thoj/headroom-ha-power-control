"""What one control step shares between its parts: the step's figures and each charger's plan."""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from .allocate import Claim
from .model import CarConfig, ChargerConfig, ChargerReading, ControlConfig
from .state import ChargerState

# Deadline groups, best first (S10). A car whose real charge is at target needs nothing
# and gets what is left over.
GROUP_AT_RISK, GROUP_NORMAL, GROUP_SATISFIED = 0, 1, 2
GROUP_CHARGE_NOW = -1  # C18: ahead even of at-risk cars.


@dataclass(frozen=True)
class Context:
    """Figures shared by every charger decision in one step."""

    config: ControlConfig
    now: datetime
    projected_kwh: float
    headroom_kwh: float
    left: timedelta
    safe_mode: bool
    budget_kwh: float
    excluded: frozenset[str] = frozenset()  # C18
    circuit_used_a: dict[str, float] = field(default_factory=dict)  # By excluded chargers.

    @property
    def over_budget(self) -> bool:
        return self.headroom_kwh < 0

    @property
    def in_tail(self) -> bool:
        """K5: the last minutes of the window, when no current is raised."""
        return self.left <= self.config.no_raise_tail

    def against_budget(self) -> str:
        budget = self.budget_kwh
        return f"projected {self.projected_kwh:.1f} kWh against a budget of {budget:.1f}"


@dataclass
class Plan:
    """One charger in this step: what it reads, what it may claim and what it holds."""

    charger: ChargerConfig
    reading: ChargerReading
    cs: ChargerState
    order: int
    w_per_a: float
    group: int = GROUP_NORMAL
    claim: Claim | None = None
    target_a: int = 0
    held_a: float = 0.0  # Counted against the budget after this step's decisions.
    holding: bool = False  # G4: held at its minimum, as it cannot be stopped.
    view: str = "idle"
    car: CarConfig | None = None  # The linked car, while it is plugged in here.
    limit_a: int = 0  # The limit the charger reports.
    counted_a: int = 0  # What it is counted at: the limit, or its real draw (C16).


def circuit_cap_a(config: ControlConfig, charger: ChargerConfig) -> int:
    """The most current a charger can get on its circuit."""
    if charger.circuit_id is None:
        return charger.max_current_a
    return math.floor(config.circuit(charger.circuit_id).rated_current_a + 1e-9)
