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
    ttl_minute: timedelta = timedelta(minutes=1)  # Shorter with a short window (N9).
    # Worked out again only when a limit changes: chargers ask many times per tick.
    _limits: tuple[float, float, float] = field(init=False, repr=False)
    _phases: int = field(init=False, repr=False)

    def __post_init__(self) -> None:
        self._changed()

    def _changed(self) -> None:
        chosen = self.dynamic_a
        if chosen is None and self.on_offline:
            chosen = self.offline_a
        rating = self.rating_a
        if chosen is None:
            self._limits = (rating, rating, rating)
        else:
            self._limits = (min(chosen[0], rating), min(chosen[1], rating), min(chosen[2], rating))
        self._phases = 1 if min(self._limits[1], self._limits[2]) < EASEE_MIN_CURRENT_A else 3

    def update(self, now: datetime) -> None:
        if self.expires_at is not None and now >= self.expires_at:
            self.dynamic_a, self.expires_at = None, None
            self.on_offline, self.expired_at = True, now
            self._changed()

    def set_dynamic(self, currents: tuple[int, int, int], ttl_minutes: int, now: datetime) -> None:
        self.dynamic_a = currents
        self.expires_at = now + self.ttl_minute * ttl_minutes if ttl_minutes > 0 else None
        self.on_offline = False
        self._changed()

    def set_offline(self, currents: tuple[int, int, int]) -> None:
        self.offline_a = currents
        self._changed()

    def restart(self) -> None:
        self.dynamic_a = (RESTART_LIMIT_A,) * 3
        self.expires_at, self.on_offline = None, False
        self._changed()

    def limits(self) -> tuple[float, float, float]:
        """The current per phase the chargers on it may draw together."""
        return self._limits

    @property
    def phases(self) -> int:
        return self._phases
