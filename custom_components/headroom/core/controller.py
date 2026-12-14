"""The control step: readings and the time go in, commands come out (R3, R4).

Step 1 scope (docs/Implementation.md): chargers in full control under a fixed hour budget.
Chargers already get headroom in priority order so step 2 can add equal splits, cars,
loads and thermostats without reshaping this function.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from .budget import (
    allowed_power_w,
    energy_kwh,
    headroom_kwh,
    house_load_w,
    projected_use_kwh,
    time_left,
    window_start,
)
from .charger import charger_watts_per_amp, current_limit_a, target_current_a
from .const import MAX_HOURLY_TOTALS, MAX_RESENDS
from .limiter import differs_from_reported, interval_elapsed, may_send
from .model import (
    ChargerConfig,
    ChargerReading,
    ChargerStatus,
    Command,
    ControlConfig,
    MeterReading,
    PauseCharger,
    Readings,
    ResumeCharger,
    SetChargerLimit,
    Status,
)
from .state import ChargerState, ControlState

# The meter reader's own hour counter may reset well after the clock hour: the amsleser.no
# reader on the probe home resets about 42 s late. After the controller itself sees a
# window roll over, it trusts the counter only once the counter has reset or its value
# fits a fresh window, however long that takes; until then it uses integrated power (M6).
# When the controller starts in the middle of a window, no stale value is expected, so the
# counter is trusted once this long has passed since the window began.
METER_START_GRACE = timedelta(seconds=120)
METER_FRESH_TOLERANCE_KWH = 0.05
# A gap between steps longer than this across a window boundary counts as a fresh start.
CONTINUOUS_GAP = timedelta(minutes=5)

_ACTIVE = (ChargerStatus.CHARGING, ChargerStatus.CONNECTED)


@dataclass(frozen=True)
class StepResult:
    """The outcome of one control step."""

    state: ControlState
    commands: tuple[Command, ...]
    status: Status


@dataclass(frozen=True)
class _Context:
    """Figures shared by every charger decision in one step."""

    config: ControlConfig
    now: datetime
    projected_kwh: float
    headroom_kwh: float
    left: timedelta
    safe_mode: bool

    @property
    def over_budget(self) -> bool:
        return self.headroom_kwh < 0

    @property
    def in_tail(self) -> bool:
        """K5: the last minutes of the window, when no current is raised."""
        return self.left <= self.config.no_raise_tail

    def against_budget(self) -> str:
        budget = self.config.budget.hour_budget_kwh
        return f"projected {self.projected_kwh:.1f} kWh against a budget of {budget:.1f}"


def step(config: ControlConfig, state: ControlState, readings: Readings) -> StepResult:
    """Run one control step. Pure: the given state is not changed (R4, R6)."""
    window = config.budget.window
    start = window_start(readings.now, window)  # Uses the local offset of readings.now.
    # Everything else runs in UTC: subtracting two local times that share a tzinfo
    # ignores a change to or from summer time between them.
    now = readings.now.astimezone(UTC)
    st = state.copy()

    meter = readings.meter
    safe_mode = meter is None or now - meter.updated_at > config.meter_timeout
    power_w = meter.power_w if meter is not None else (st.last_power_w or 0.0)

    _advance_window(st, now, start, window)
    energy = _energy_so_far(st, readings.meter, now, start)
    st.last_step_at = now
    st.last_power_w = power_w
    st.safe_mode = safe_mode

    left = time_left(now, window)
    usable = config.budget.usable_kwh
    projected = projected_use_kwh(energy, power_w, left)
    headroom = headroom_kwh(usable, projected)
    allowed = allowed_power_w(usable, energy, left)

    managed = {
        c.id: readings.chargers[c.id]
        for c in config.chargers
        if c.id in readings.chargers and _is_online(readings.chargers[c.id])
    }
    # K2, K7: chargers that are offline are not subtracted, so they count as house load.
    house = house_load_w(power_w, sum(r.power_w for r in managed.values()))

    if headroom > 0:
        st.headroom_positive_since = st.headroom_positive_since or now
    else:
        st.headroom_positive_since = None

    ctx = _Context(config, now, projected, headroom, left, safe_mode)
    commands: list[Command] = []
    available = allowed - house
    # C13: headroom goes to chargers in priority order; the order added breaks ties.
    for charger in sorted(config.chargers, key=lambda c: c.priority):
        reading = managed.get(charger.id)
        cs = st.charger(charger.id)
        if reading is None:
            _reset_raise(cs)
            continue
        held_a = _decide_charger(ctx, charger, reading, cs, available, commands)
        available -= held_a * charger_watts_per_amp(charger)

    if commands:
        st.last_reason = commands[-1].reason

    status = Status(
        window_start=start,
        window_end=start + window,
        energy_kwh=energy,
        projected_kwh=projected,
        budget_kwh=config.budget.hour_budget_kwh,
        headroom_kwh=headroom,
        headroom_w=allowed - power_w,
        house_w=house,
        safe_mode=safe_mode,
    )
    return StepResult(st, tuple(commands), status)


# ---------------------------------------------------------------- energy this window


def _advance_window(st: ControlState, now: datetime, start: datetime, window: timedelta) -> None:
    """Add energy since the last step and roll the window over at its end (M3)."""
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


def _energy_so_far(
    st: ControlState, meter: MeterReading | None, now: datetime, start: datetime
) -> float:
    """Energy imported this window: the meter's hour counter when trusted, else integrated."""
    if meter is None or meter.hour_import_kwh is None:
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
        # The counter reset after it was trusted, for example when the controller started
        # in the first seconds of a window. What it counted before the reset stays counted.
        st.meter_hour_offset_kwh += st.last_meter_hour_kwh
    st.last_meter_hour_kwh = value

    if not st.meter_hour_trusted:
        return st.integrated_kwh
    counted = value + st.meter_hour_offset_kwh
    st.meter_hour_max_kwh = max(st.meter_hour_max_kwh or 0.0, counted)
    since_report = max(now - meter.updated_at, timedelta(0))
    return counted + energy_kwh(meter.power_w, since_report)


# ---------------------------------------------------------------- chargers


def _is_online(reading: ChargerReading) -> bool:
    return reading.online and reading.status is not ChargerStatus.UNAVAILABLE


def _reset_raise(cs: ChargerState) -> None:
    cs.raise_since = None
    cs.raise_floor_a = None


def _track_raise(cs: ChargerState, ctx: _Context, target_a: int) -> int | None:
    """K4: return the current a raise may go to, once room has lasted the hold time.

    The raise goes to the lowest target seen during the hold, so a brief dip in house
    load cannot pull the current up.
    """
    now = ctx.now
    if cs.raise_since is None:
        cs.raise_since = now
    cs.raise_floor_a = target_a if cs.raise_floor_a is None else min(cs.raise_floor_a, target_a)
    if now - cs.raise_since < ctx.config.increase_hold or ctx.in_tail:
        return None
    return cs.raise_floor_a


def _record_send(cs: ChargerState, value_a: int | None, ctx: _Context) -> None:
    if value_a is not None:
        cs.resends = cs.resends + 1 if cs.last_sent_a == value_a else 0
        cs.last_sent_a = value_a
    cs.last_sent_at = ctx.now


def _limit_allowed(
    cs: ChargerState, ctx: _Context, value_a: int, reported: float | None, *, urgent: bool
) -> bool:
    if cs.last_sent_a == value_a and cs.resends >= MAX_RESENDS:
        return False  # U4: gave up re-sending; the charger keeps refusing this value.
    return may_send(
        target_a=value_a,
        reported_limit_a=reported,
        last_sent_a=cs.last_sent_a,
        last_sent_at=cs.last_sent_at,
        now=ctx.now,
        min_interval=ctx.config.min_update_interval,
        readback_wait=ctx.config.readback_wait,
        urgent=urgent,
    )


def _decide_charger(
    ctx: _Context,
    charger: ChargerConfig,
    reading: ChargerReading,
    cs: ChargerState,
    available_w: float,
    commands: list[Command],
) -> int:
    """Decide one charger's commands. Returns the current it holds, for the next charger."""
    if cs.paused_by_us and reading.status in _ACTIVE:
        cs.paused_by_us = False  # Someone else resumed it; treat it as running.
    if reading.status is ChargerStatus.DISCONNECTED:
        cs.paused_by_us = False
    if reading.status not in _ACTIVE and not cs.paused_by_us:
        _reset_raise(cs)  # C16: no car, done, or paused by someone else: no share.
        return 0

    if ctx.safe_mode:
        return _safe_mode(ctx, charger, reading, cs, commands)

    target = target_current_a(available_w, charger)
    if cs.paused_by_us:
        return _maybe_resume(ctx, charger, reading, cs, target, commands)

    current = current_limit_a(reading.reported_limit_a)
    if target < charger.min_current_a:
        return _maybe_pause(ctx, charger, reading, cs, current, commands)

    if target < current:
        _reset_raise(cs)
        urgent = ctx.over_budget
        if _limit_allowed(cs, ctx, target, reading.reported_limit_a, urgent=urgent):
            commands.append(
                SetChargerLimit(
                    charger.id,
                    target,
                    f"{charger.name} reduced from {_amps(reading.reported_limit_a)} to "
                    f"{target} A: {ctx.against_budget()}",
                    urgent=urgent,
                )
            )
            _record_send(cs, target, ctx)
            return target
        return min(current, charger.max_current_a)

    if target > current:
        new = _track_raise(cs, ctx, target)
        if new is not None and _limit_allowed(cs, ctx, new, reading.reported_limit_a, urgent=False):
            commands.append(
                SetChargerLimit(
                    charger.id,
                    new,
                    f"{charger.name} raised from {current} A to {new} A: {ctx.against_budget()}",
                )
            )
            _record_send(cs, new, ctx)
            _reset_raise(cs)
            return new
        return current

    _reset_raise(cs)
    return current


def _maybe_pause(
    ctx: _Context,
    charger: ChargerConfig,
    reading: ChargerReading,
    cs: ChargerState,
    current: int,
    commands: list[Command],
) -> int:
    """C12: less than the minimum is available, so the charger pauses."""
    _reset_raise(cs)
    now = ctx.now
    if not (
        ctx.over_budget or interval_elapsed(cs.last_sent_at, now, ctx.config.min_update_interval)
    ):
        return min(current, charger.max_current_a)
    commands.append(
        PauseCharger(
            charger.id,
            f"{charger.name} paused: {charger.min_current_a} A does not fit, "
            f"{ctx.against_budget()}",
        )
    )
    cs.paused_by_us = True
    cs.paused_at = now
    _record_send(cs, None, ctx)
    return 0


def _maybe_resume(
    ctx: _Context,
    charger: ChargerConfig,
    reading: ChargerReading,
    cs: ChargerState,
    target: int,
    commands: list[Command],
) -> int:
    """Resume a charger the addon paused, after its minimum pause (C17) and a steady hold."""
    now = ctx.now
    if target < charger.min_current_a:
        _reset_raise(cs)
        return 0
    new = _track_raise(cs, ctx, target)
    paused_long_enough = cs.paused_at is None or now - cs.paused_at >= ctx.config.min_pause
    if new is None or not paused_long_enough:
        return 0
    if differs_from_reported(new, reading.reported_limit_a):
        commands.append(
            SetChargerLimit(
                charger.id,
                new,
                f"{charger.name} set to {new} A before resuming: {ctx.against_budget()}",
            )
        )
        _record_send(cs, new, ctx)
    commands.append(
        ResumeCharger(
            charger.id,
            f"{charger.name} resumed at {new} A: room for at least {charger.min_current_a} A, "
            f"{ctx.against_budget()}",
        )
    )
    _record_send(cs, None, ctx)
    cs.paused_by_us = False
    cs.paused_at = None
    _reset_raise(cs)
    return new


def _safe_mode(
    ctx: _Context,
    charger: ChargerConfig,
    reading: ChargerReading,
    cs: ChargerState,
    commands: list[Command],
) -> int:
    """K6: the meter is lost, so running chargers drop to their fallback current."""
    _reset_raise(cs)
    if cs.paused_by_us:
        return 0
    fallback = charger.min_current_a
    if _limit_allowed(cs, ctx, fallback, reading.reported_limit_a, urgent=True):
        seconds = int(ctx.config.meter_timeout.total_seconds())
        commands.append(
            SetChargerLimit(
                charger.id,
                fallback,
                f"{charger.name} set to {fallback} A: meter lost, no power value for {seconds} s",
                urgent=True,
            )
        )
        _record_send(cs, fallback, ctx)
    return fallback


def _amps(reported_limit_a: float | None) -> str:
    return "no limit" if reported_limit_a is None else f"{current_limit_a(reported_limit_a)} A"
