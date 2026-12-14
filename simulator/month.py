"""The true month: day peaks from what the house really imported, and the budget they allow.

Written apart from the control core on purpose, so the rules check the core against an
independent figure (B4 to B10). Also gives the month values a reader like amsleser.no
reports: its tariff threshold and the three month peaks.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, tzinfo


@dataclass
class TrueMonth:
    tz: tzinfo
    static_kwh: float
    dynamic: bool = False
    steps: tuple[float, ...] = (2.0, 5.0, 10.0, 15.0, 20.0, 25.0)
    ceiling_kwh: float | None = None
    day_peaks: dict[str, float] = field(default_factory=dict)
    _hour: datetime | None = None
    _hour_kwh: float = 0.0

    def add_window(self, start: datetime, kwh: float) -> None:
        local = start.astimezone(self.tz)
        hour = local.replace(minute=0, second=0, microsecond=0)
        self._hour_kwh = self._hour_kwh + kwh if hour == self._hour else kwh
        self._hour = hour
        day = local.date().isoformat()
        self.day_peaks[day] = max(self.day_peaks.get(day, 0.0), self._hour_kwh)

    def peaks(self, now: datetime) -> list[float]:
        """This month's three highest day peaks, highest first."""
        month = now.astimezone(self.tz).strftime("%Y-%m")
        days = [kwh for day, kwh in self.day_peaks.items() if day.startswith(month)]
        return sorted(days, reverse=True)[:3]

    def average(self, now: datetime) -> float:
        return sum(self.peaks(now)) / 3.0

    def threshold(self, now: datetime) -> float:
        """The upper limit of the step the month is in, as the reader reports it."""
        average = self.average(now)
        return next((s for s in self.steps if average <= s + 1e-9), average)

    def budget(self, now: datetime) -> float:
        """The most an hour starting now may import without raising the month's step."""
        if not self.dynamic:
            return self.static_kwh
        local = now.astimezone(self.tz)
        month, today = local.strftime("%Y-%m"), local.date().isoformat()
        other_days = sorted(
            (kwh for day, kwh in self.day_peaks.items() if day.startswith(month) and day != today),
            reverse=True,
        )
        limit = self.threshold(now)
        allowed = min(limit, 3 * limit - sum(other_days[:2]))
        if self.ceiling_kwh is not None:
            allowed = min(allowed, self.ceiling_kwh)
        return max(self.static_kwh, allowed)
