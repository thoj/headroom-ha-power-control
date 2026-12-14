"""House load the addon does not control: a base load plus timed peaks."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime


@dataclass(frozen=True)
class LoadEvent:
    """Extra house load between ``start`` and ``end``, such as oven and hob together."""

    start: datetime
    end: datetime
    power_w: float


@dataclass
class HouseLoad:
    """Base load plus any events running at the time."""

    base_w: float
    events: list[LoadEvent] = field(default_factory=list)

    def power_w(self, now: datetime) -> float:
        extra = sum(e.power_w for e in self.events if e.start <= now < e.end)
        return max(self.base_w + extra, 0.0)
