"""This window's energy and the month's budget (M3, M6, B5 to B10), kept in the control state."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta, tzinfo

from .budget import energy_kwh, window_start
from .const import MAX_HOUR_IMPORT_KWH, MAX_HOURLY_TOTALS
from .model import ControlConfig, MeterReading, MonthBudget
from .month import add_window_total, month_budget, month_key
from .state import ControlState

# The meter reader's own hour counter may reset well after the clock hour: the amsleser.no
# reader on the probe home resets about 42 s late. After the controller itself sees a
# window roll over, it trusts the counter only once the counter has reset or its value
# fits a fresh window, however long that takes; until then it uses integrated power (M6).
# When the controller starts in the middle of a window, no stale value is expected, so the
# counter is trusted once this long has passed since the window began.
METER_START_GRACE = timedelta(seconds=120)


METER_FRESH_TOLERANCE_KWH = 0.05

# A counter that steps back later than this into a window has not reset: it is a glitch,
# and the higher value it had stands. On 2026-12-15 the real home's reader dropped out at
# 22:51 and its hour counter went from 7.91 to 7.88 kWh; taken as a reset, the 7.91 was
# counted twice, the hour showed 16 kWh against 10 and both chargers were paused.
METER_RESET_WINDOW = timedelta(minutes=5)


# A gap between steps longer than this across a window boundary counts as a fresh start.
CONTINUOUS_GAP = timedelta(minutes=5)


def update_month(
    config: ControlConfig,
    st: ControlState,
    meter: MeterReading | None,
    local_now: datetime,
    start: datetime,
    prev: datetime | None,
) -> MonthBudget:
    """The effective budget for this step (B5 to B10), keeping track of the month."""
    window = config.budget.window
    now = local_now.astimezone(UTC)
    first = local_now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    first_window = window_start(first, window)
    key = month_key(local_now)
    missed = prev is not None and now - prev > window
    if st.month_key != key:
        # Complete only if the controller ran into the month, or started in its first window.
        ran_in = st.month_key is not None and prev is not None and not missed
        st.month_complete = ran_in or start == first_window
        st.month_key = key
    elif missed:
        st.month_complete = False  # A whole window went by unseen; a peak may be missing.
    # The reader's month values may lag the new month, as its hour counter lags the hour.
    use_meter = meter is not None and start != first_window
    return month_budget(
        config.budget,
        {day: kwh for day, kwh in st.day_peaks if day[:7] == key},  # B10
        local_now.date().isoformat(),
        st.month_complete,
        meter.month_threshold_kwh if use_meter and meter is not None else None,
        meter.month_peaks_kwh if use_meter and meter is not None else None,
    )


def advance_window(
    st: ControlState, now: datetime, start: datetime, window: timedelta, tz: tzinfo | None
) -> None:
    """Add energy since the last step and roll the window over at its end (M3, B7)."""
    prev = st.last_step_at
    power = st.last_power_w or 0.0

    if st.window_start is None:
        st.window_start = start
        st.integrated_kwh = 0.0
        st.window_from_rollover = False
    elif st.window_start != start:
        old_end = st.window_start + window
        if prev is not None and prev < old_end:
            st.integrated_kwh += energy_kwh(power, old_end - prev)
        total = st.meter_hour_max_kwh if st.meter_hour_max_kwh is not None else st.integrated_kwh
        st.hourly_totals = (*st.hourly_totals, (st.window_start, total))[-MAX_HOURLY_TOTALS:]
        st.day_peaks, st.peak_hour_start, st.peak_hour_kwh = add_window_total(
            st.day_peaks, st.peak_hour_start, st.peak_hour_kwh, st.window_start, total, tz
        )
        carry_from = max(start, prev) if prev is not None else start
        st.window_start = start
        st.integrated_kwh = energy_kwh(power, now - carry_from)
        st.meter_hour_max_kwh = None
        st.meter_hour_trusted = False
        st.meter_hour_offset_kwh = 0.0
        # Only a boundary the controller ran through can leave a stale counter behind.
        st.window_from_rollover = prev is not None and now - prev <= CONTINUOUS_GAP
    elif prev is not None:
        st.integrated_kwh += energy_kwh(power, now - prev)


def energy_so_far(
    st: ControlState, meter: MeterReading | None, now: datetime, start: datetime
) -> float:
    """Energy imported this window: the meter's hour counter when trusted, else integrated."""
    if meter is None or meter.hour_import_kwh is None:
        return st.integrated_kwh
    if meter.hour_import_kwh > MAX_HOUR_IMPORT_KWH:  # M2: not an hour counter.
        st.meter_hour_trusted = False
        return st.integrated_kwh

    value = meter.hour_import_kwh
    if not st.meter_hour_trusted:
        reset_seen = st.last_meter_hour_kwh is not None and value < st.last_meter_hour_kwh
        fits_fresh = value <= st.integrated_kwh + METER_FRESH_TOLERANCE_KWH
        started_mid_window = (
            not st.window_from_rollover and meter.updated_at - start >= METER_START_GRACE
        )
        if reset_seen or fits_fresh:
            # A late reset books this window's first seconds to the previous hour. Integrated
            # power since the window began, less what the counter has counted since its
            # reset, puts that energy back.
            st.meter_hour_offset_kwh = max(st.integrated_kwh - value, 0.0)
            st.meter_hour_trusted = True
        elif started_mid_window:
            st.meter_hour_offset_kwh = 0.0
            st.meter_hour_trusted = True
    elif st.last_meter_hour_kwh is not None and value < st.last_meter_hour_kwh:
        if meter.updated_at - start <= METER_RESET_WINDOW:
            # The counter reset after it was trusted, for example when the controller started
            # in the first seconds of a window. What it counted before the reset stays counted.
            st.meter_hour_offset_kwh += st.last_meter_hour_kwh
        else:
            value = st.last_meter_hour_kwh  # A glitch, not a reset: the higher value stands.
    st.last_meter_hour_kwh = value

    if not st.meter_hour_trusted:
        return st.integrated_kwh
    counted = value + st.meter_hour_offset_kwh
    st.meter_hour_max_kwh = max(st.meter_hour_max_kwh or 0.0, counted)
    since_report = max(now - meter.updated_at, timedelta(0))
    return counted + energy_kwh(meter.power_w, since_report)
