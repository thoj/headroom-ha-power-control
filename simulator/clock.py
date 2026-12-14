"""A simulated clock with fixed ticks. It always runs in UTC; local time is derived."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta, tzinfo


@dataclass
class SimClock:
    """Fixed ticks from ``start`` until ``end``, across hour and month boundaries."""

    start: datetime
    end: datetime
    tick: timedelta
    tz: tzinfo

    def ticks(self) -> Iterator[datetime]:
        """Every tick time, in UTC."""
        now = self.start.astimezone(UTC)
        end = self.end.astimezone(UTC)
        while now < end:
            yield now
            now += self.tick

    def local(self, now: datetime) -> datetime:
        """A tick time in the scenario's local time zone, as Home Assistant would give it."""
        return now.astimezone(self.tz)
