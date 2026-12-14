"""A simulated AMS meter reader, like amsleser.no over MQTT (M1 to M5)."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta, tzinfo

from custom_components.headroom.core.budget import energy_kwh, window_start
from custom_components.headroom.core.model import MeterReading


@dataclass
class SimMeter:
    """Reports import power every ``interval`` and, optionally, this hour's import.

    The meter keeps its own hour, on its own clock, which may be ``clock_offset`` off the
    Home Assistant clock. ``silent_from`` makes it stop reporting (meter lost).
    """

    tz: tzinfo
    window: timedelta = timedelta(hours=1)
    interval: timedelta = timedelta(seconds=2)
    has_hour_import: bool = True
    clock_offset: timedelta = timedelta(0)
    silent_from: datetime | None = None
    hour_kwh: float = 0.0
    month_threshold_kwh: float | None = None  # Set by the runner when the reader gives it.
    month_peaks_kwh: tuple[float, ...] | None = None
    _hour_start: datetime | None = None
    _last: MeterReading | None = None
    _last_report_at: datetime | None = field(default=None, repr=False)

    def _meter_hour(self, now: datetime) -> datetime:
        return window_start((now + self.clock_offset).astimezone(self.tz), self.window)

    def accumulate(self, start: datetime, duration: timedelta, power_w: float) -> None:
        """Add the energy of ``power_w`` over ``duration`` from ``start`` to the meter's hour."""
        end = start + duration
        boundary = self._meter_hour(start) + self.window - self.clock_offset
        if end > boundary:
            self.accumulate(start, boundary - start, power_w)
            self.accumulate(boundary, end - boundary, power_w)
            return
        hour = self._meter_hour(start)
        if hour != self._hour_start:
            self._hour_start = hour
            self.hour_kwh = 0.0
        self.hour_kwh += energy_kwh(power_w, duration)

    def observe(self, now: datetime, power_w: float) -> None:
        """Report the current power if the interval has passed and the meter is not silent."""
        if self.silent_from is not None and now >= self.silent_from:
            return
        if self._last_report_at is not None and now - self._last_report_at < self.interval:
            return
        if self._meter_hour(now) != self._hour_start:
            self._hour_start = self._meter_hour(now)
            self.hour_kwh = 0.0
        self._last_report_at = now
        self._last = MeterReading(
            power_w=power_w,
            updated_at=now,
            hour_import_kwh=round(self.hour_kwh, 4) if self.has_hour_import else None,
            month_threshold_kwh=self.month_threshold_kwh,
            month_peaks_kwh=self.month_peaks_kwh,
        )

    def read(self) -> MeterReading | None:
        return self._last
