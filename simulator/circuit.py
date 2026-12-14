"""A simulated Easee circuit: its dynamic limit with a time to live, and its offline limit.

As Easee documents it: when the time to live runs out the circuit falls back to its
offline limit, and a charger restart sets the dynamic limit to 40 A on Easee Home. Phases
2 and 3 below 6 A leave the chargers on 1 phase.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta

RESTART_LIMIT_A = 40
EASEE_MIN_CURRENT_A = 6


@dataclass
class SimCircuit:
    id: str
    rating_a: float
    chargers: list[str] = field(default_factory=list)
    dynamic_a: tuple[int, int, int] | None = None
    expires_at: datetime | None = None
    offline_a: tuple[int, int, int] | None = None
    on_offline: bool = False
    expired_at: datetime | None = None  # When the time to live last ran out.

    def update(self, now: datetime) -> None:
        if self.expires_at is not None and now >= self.expires_at:
            self.dynamic_a, self.expires_at = None, None
            self.on_offline, self.expired_at = True, now

    def set_dynamic(self, currents: tuple[int, int, int], ttl_minutes: int, now: datetime) -> None:
        self.dynamic_a = currents
        self.expires_at = now + timedelta(minutes=ttl_minutes) if ttl_minutes > 0 else None
        self.on_offline = False

    def restart(self) -> None:
        self.dynamic_a = (RESTART_LIMIT_A,) * 3
        self.expires_at, self.on_offline = None, False

    def limits(self) -> tuple[float, float, float]:
        """The current per phase the chargers on it may draw together."""
        if self.dynamic_a is not None:
            chosen: tuple[float, ...] = self.dynamic_a
        elif self.on_offline and self.offline_a is not None:
            chosen = self.offline_a
        else:
            chosen = (self.rating_a,) * 3
        p1, p2, p3 = (min(a, self.rating_a) for a in chosen)
        return (p1, p2, p3)

    @property
    def phases(self) -> int:
        _p1, p2, p3 = self.limits()
        return 1 if min(p2, p3) < EASEE_MIN_CURRENT_A else 3
