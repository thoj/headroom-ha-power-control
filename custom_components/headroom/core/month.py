"""The month's peaks, its tariff step and the effective hour budget (B4 to B10).

Grid companies charge by the average of the three highest hours on three different days
in the month (B7). Days with no data yet count as zero, so one cold day early in the month
does not raise the budget: the average is the lowest the month's final average can be.

The effective budget is the upper limit of the step the month is already in (B5), but
never more than keeps the three-peak average inside that step: today's hour may reach at
most three times the limit minus the two highest peaks on other days. So the addon never
pushes the month into a higher step on purpose (B8), and never goes below the static budget.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from datetime import datetime, tzinfo

from .model import BudgetConfig, MonthBudget

_EPS = 1e-9
PEAK_DAYS = 3


def month_key(local: datetime) -> str:
    """The local month a moment falls in, as YYYY-MM."""
    return f"{local.year:04d}-{local.month:02d}"


def add_window_total(
    day_peaks: tuple[tuple[str, float], ...],
    hour_start: str | None,
    hour_kwh: float,
    window_start: datetime,
    total_kwh: float,
    tz: tzinfo | None,
) -> tuple[tuple[tuple[str, float], ...], str, float]:
    """Book one finished window into its local clock hour and that day's peak.

    Windows shorter than an hour add up into their hour. Days of earlier months are dropped,
    so a new month starts with no peaks (B10). Returns the day peaks, sorted by day, and the
    hour being added up.
    """
    local = window_start.astimezone(tz)
    hour = local.replace(minute=0, second=0, microsecond=0).isoformat()
    hour_kwh = hour_kwh + total_kwh if hour == hour_start else total_kwh
    day = local.date().isoformat()
    peaks = {d: kwh for d, kwh in day_peaks if d[:7] == day[:7]}
    peaks[day] = max(peaks.get(day, 0.0), hour_kwh)
    return tuple(sorted(peaks.items())), hour, hour_kwh


def three_peak_average(peaks: Iterable[float]) -> float:
    """B7: the average of the three highest day peaks; missing days count as zero."""
    top = sorted(peaks, reverse=True)[:PEAK_DAYS]
    return sum(top) / PEAK_DAYS


def step_limit(average_kwh: float, steps: tuple[float, ...]) -> float:
    """B4, B5: the upper limit of the step the average is in. Past the last step, the average."""
    for limit in steps:
        if average_kwh <= limit + _EPS:
            return limit
    return average_kwh


def month_budget(
    config: BudgetConfig,
    day_peaks: Mapping[str, float],
    today: str,
    complete: bool,
    meter_threshold_kwh: float | None = None,
    meter_peaks_kwh: tuple[float, ...] | None = None,
) -> MonthBudget:
    """The effective hour budget for this hour.

    ``day_peaks`` are this month's own day peaks by ISO date, and ``complete`` says the
    addon has seen the whole month so far. The reader's values, when given, take the place
    of the addon's own (B6). The reader's peaks carry no day, so today's peak may be among
    them; counting it as another day's only lowers the budget.
    """
    static = config.hour_budget_kwh
    if meter_peaks_kwh is not None:
        peaks = sorted(meter_peaks_kwh, reverse=True)[:PEAK_DAYS]
        others = peaks
        source = "meter"
    elif complete:
        peaks = sorted(day_peaks.values(), reverse=True)[:PEAK_DAYS]
        others = sorted((kwh for day, kwh in day_peaks.items() if day != today), reverse=True)
        source = "own"
    else:
        # Part of the month is unknown, so a peak may be missing: stay at the static budget.
        own = tuple(sorted(day_peaks.values(), reverse=True)[:PEAK_DAYS])
        if config.dynamic:
            return MonthBudget(static, "static: month not yet fully known", peaks_kwh=own)
        return MonthBudget(static, peaks_kwh=own)
    average = three_peak_average(peaks)
    if meter_threshold_kwh is not None:
        limit = meter_threshold_kwh
        source = "meter" if meter_peaks_kwh is not None else "meter step, own peaks"
    else:
        limit = step_limit(average, config.tariff_steps_kwh)
    if not config.dynamic:  # B2: the month is shown, but the budget stays static.
        return MonthBudget(static, "static", average, limit, tuple(peaks))
    budget = min(limit, PEAK_DAYS * limit - sum(others[: PEAK_DAYS - 1]))
    if config.ceiling_kwh is not None:
        budget = min(budget, config.ceiling_kwh)  # B9
    return MonthBudget(max(static, budget), source, average, limit, tuple(peaks))
