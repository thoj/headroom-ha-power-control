"""Budget window, projected hour use and headroom (B1 to B3, K1, K2, M3, M6).

All functions are pure. Datetimes must be timezone-aware. Window boundaries follow the
local clock of the datetime passed in, so a one-hour window always starts on the local
hour, also across a change to or from summer time (M6).
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


def _require_aware(moment: datetime) -> None:
    if moment.tzinfo is None or moment.utcoffset() is None:
        raise ValueError("datetimes passed to the control logic must be timezone-aware")


def window_start(now: datetime, window: timedelta) -> datetime:
    """Start of the budget window that holds ``now``, in UTC (B1).

    Windows are aligned to local midnight using the UTC offset ``now`` carries.
    """
    _require_aware(now)
    offset = now.utcoffset() or timedelta(0)
    now_utc = now.astimezone(UTC)  # Arithmetic in UTC: local wall-clock maths breaks at DST.
    into_window = (now_utc - _EPOCH + offset) % window
    return now_utc - into_window


def time_left(now: datetime, window: timedelta) -> timedelta:
    """Time left until the current window ends."""
    return window_start(now, window) + window - now


def hours(delta: timedelta) -> float:
    """A timedelta in hours."""
    return delta.total_seconds() / 3600.0


def energy_kwh(power_w: float, duration: timedelta) -> float:
    """Energy of a constant power over a duration."""
    return power_w * hours(duration) / 1000.0


def projected_use_kwh(energy_so_far_kwh: float, power_w: float, left: timedelta) -> float:
    """K1: energy imported so far plus current import power times the time left."""
    return energy_so_far_kwh + energy_kwh(max(power_w, 0.0), left)


def headroom_kwh(usable_budget_kwh: float, projected_kwh: float) -> float:
    """B3: budget minus safety margin minus projected use. Positive means room to add load."""
    return usable_budget_kwh - projected_kwh


def house_load_w(meter_power_w: float, controlled_w: float) -> float:
    """K2: house load the addon does not control, never below zero."""
    return max(meter_power_w - controlled_w, 0.0)


def allowed_power_w(usable_budget_kwh: float, energy_so_far_kwh: float, left: timedelta) -> float:
    """The average import power that uses exactly the rest of the budget in the time left.

    ``left`` is floored at one second to keep the figure finite at the window boundary.
    The result is negative once the budget is already used up.
    """
    left_h = max(hours(left), 1.0 / 3600.0)
    return (usable_budget_kwh - energy_so_far_kwh) * 1000.0 / left_h
