"""Car arithmetic: charge level in use, energy needed, charging window and deadline (S1 to S12).

Plain functions over plain values. The controller keeps what a car remembers in
``CarState`` and calls these once per step.
"""

from __future__ import annotations

from datetime import datetime, time, timedelta

from .const import ON_TRACK_MARGIN, SOC_FRESH
from .model import CarConfig, CarReading, DeadlineStatus


def real_soc(reading: CarReading | None, now: datetime) -> float | None:
    """S2: the car's own state of charge while it is fresh, else None."""
    if reading is None or reading.soc_pct is None or reading.soc_updated_at is None:
        return None
    if now - reading.soc_updated_at > SOC_FRESH:
        return None
    return max(0.0, min(100.0, reading.soc_pct))


def assumed_soc(base_pct: float, delivered_kwh: float, car: CarConfig) -> float:
    """S5: the assumed state of charge, moved up by the energy delivered since it was set."""
    return min(100.0, base_pct + delivered_kwh * car.efficiency / car.capacity_kwh * 100.0)


def energy_needed_kwh(soc_pct: float, car: CarConfig) -> float:
    """S8: the gap between target and charge, times capacity, divided by efficiency."""
    return max(0.0, car.target_pct - soc_pct) / 100.0 * car.capacity_kwh / car.efficiency


def next_at_or_after(clock: time, now: datetime) -> datetime:
    """The first moment at or after ``now`` (local, aware) whose local time is ``clock``."""
    candidate = now.replace(hour=clock.hour, minute=clock.minute, second=0, microsecond=0)
    if candidate < now:
        candidate = (candidate + timedelta(days=1)).replace(hour=clock.hour, minute=clock.minute)
    # Re-attach the zone offset for the new date (summer time may differ).
    return candidate.astimezone(now.tzinfo) if candidate.tzinfo is not None else candidate


def window_open(car: CarConfig, now: datetime) -> bool:
    """S12: True when the car may charge now, that is from not-before up to ready-by."""
    if car.not_before is None:
        return True
    start, end, clock = car.not_before, car.ready_by, now.timetz().replace(tzinfo=None)
    if start == end:
        return True
    if start < end:
        return start <= clock < end
    return clock >= start or clock < end  # The window runs past midnight.


def charging_starts(car: CarConfig, now: datetime) -> datetime:
    """When charging may start: now, or the next not-before time."""
    if window_open(car, now) or car.not_before is None:
        return now
    return next_at_or_after(car.not_before, now)


def deadline_status(
    needed_kwh: float,
    *,
    min_power_w: float,
    max_power_w: float,
    starts: datetime,
    ready_by: datetime,
    previous: DeadlineStatus,
) -> DeadlineStatus:
    """S9: compare the energy still needed with what the charger can deliver in time.

    Will miss: even the maximum current until ready-by is not enough. At risk: the minimum
    current until ready-by is not enough, so the car needs more than the least share. A car
    at risk returns to on track only with a margin, so the status does not flap.
    """
    if needed_kwh <= 0:
        return DeadlineStatus.ON_TRACK
    hours = max((ready_by - starts).total_seconds(), 0.0) / 3600.0
    if needed_kwh > max_power_w / 1000.0 * hours:
        return DeadlineStatus.WILL_MISS
    at_min = min_power_w / 1000.0 * hours
    if previous in (DeadlineStatus.AT_RISK, DeadlineStatus.WILL_MISS):
        return (
            DeadlineStatus.AT_RISK
            if needed_kwh * ON_TRACK_MARGIN > at_min
            else (DeadlineStatus.ON_TRACK)
        )
    return DeadlineStatus.AT_RISK if needed_kwh > at_min else DeadlineStatus.ON_TRACK


def finish_at(needed_kwh: float, power_w: float, now: datetime) -> datetime | None:
    """S11: estimated finish at the present charging power, or None when not charging."""
    if needed_kwh <= 0:
        return now
    if power_w <= 0:
        return None
    return now + timedelta(hours=needed_kwh / (power_w / 1000.0))
