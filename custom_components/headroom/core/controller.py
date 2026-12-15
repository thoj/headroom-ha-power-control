"""The control step: readings and the time go in, commands come out (R3, R4).

Each step works out this window's energy and the power left for the rest of it, ranks the
chargers (at-risk cars first, then priority) and the loads and thermostats (shed order),
shares the power between them with ``share`` in the control order, then sends reductions
from the bottom of that order and restores from the top.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta, tzinfo

from .allocate import AT_RISK_GROUP, Block, Claim, share
from .budget import (
    allowed_power_w,
    energy_kwh,
    headroom_kwh,
    house_load_w,
    projected_use_kwh,
    time_left,
    window_start,
)
from .car import (
    assumed_soc,
    charging_starts,
    deadline_status,
    energy_needed_kwh,
    finish_at,
    next_at_or_after,
    real_soc,
    window_open,
)
from .charger import current_limit_a, watts_per_amp
from .circuit import (
    Circuit,
    circuit_command,
    circuit_id_of,
    circuits,
    phases_for,
    phases_seen,
)
from .const import (
    DEADLINE_CHECK,
    EASEE_RESUME_A,
    FOREIGN_CHANGE_PERIOD,
    FOREIGN_CHANGES,
    LIMIT_LOG_KEPT,
    MAX_HOUR_IMPORT_KWH,
    MAX_HOURLY_TOTALS,
    MAX_RESENDS,
    NOT_DRAWING_W,
    OWN_CHANGE_WINDOW,
    PHASE_CHANGE_GAP,
    PHASE_UP_HOLD,
    TARGET_HYSTERESIS_PCT,
    UNDER_DRAW_AFTER,
    UNDER_DRAW_TOLERANCE_A,
)
from .limiter import differs_from_reported, interval_elapsed, may_send
from .model import (
    CarConfig,
    CarReading,
    CarView,
    ChargerConfig,
    ChargerReading,
    ChargerStatus,
    ChargerView,
    Command,
    ControlConfig,
    ControlMode,
    DeadlineStatus,
    MeterReading,
    MonthBudget,
    Notify,
    PauseCharger,
    Readings,
    ResumeCharger,
    SetChargerLimit,
    SetCircuitLimit,
    SetThermostat,
    Status,
    TurnOffLoad,
)
from .month import add_window_total, month_budget, month_key
from .shed import Item, classify, may_restore, restore, shed
from .state import CarState, ChargerState, ControlState, LimitChange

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

# Deadline groups, best first (S10). A car whose real charge is at target needs nothing
# and gets what is left over.
_GROUP_AT_RISK, _GROUP_NORMAL, _GROUP_SATISFIED = 0, 1, 2
_GROUP_CHARGE_NOW = -1  # C18: ahead even of at-risk cars.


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
    budget_kwh: float
    excluded: frozenset[str] = frozenset()  # C18
    circuit_used_a: dict[str, float] = field(default_factory=dict)  # By excluded chargers.

    @property
    def over_budget(self) -> bool:
        return self.headroom_kwh < 0

    @property
    def in_tail(self) -> bool:
        """K5: the last minutes of the window, when no current is raised."""
        return self.left <= self.config.no_raise_tail

    def against_budget(self) -> str:
        budget = self.budget_kwh
        return f"projected {self.projected_kwh:.1f} kWh against a budget of {budget:.1f}"


@dataclass
class _Plan:
    """One charger in this step: what it reads, what it may claim and what it holds."""

    charger: ChargerConfig
    reading: ChargerReading
    cs: ChargerState
    order: int
    w_per_a: float
    group: int = _GROUP_NORMAL
    claim: Claim | None = None
    target_a: int = 0
    held_a: float = 0.0  # Counted against the budget after this step's decisions.
    view: str = "idle"
    extra: dict[str, object] = field(default_factory=dict)


def step(config: ControlConfig, state: ControlState, readings: Readings) -> StepResult:
    """Run one control step. Pure: the given state is not changed (R4, R6)."""
    window = config.budget.window
    local_now = readings.now
    start = window_start(local_now, window)  # Uses the local offset of readings.now.
    # Everything else runs in UTC: subtracting two local times that share a tzinfo
    # ignores a change to or from summer time between them.
    now = local_now.astimezone(UTC)
    st = state.copy()
    prev_step = st.last_step_at

    # K6: an unusable value (unavailable, say) is held like silence: the last usable reading
    # counts until it is older than the meter timeout. The reader's power dropped out for
    # about 20 s every few hours on the real home.
    meter = readings.meter if readings.meter is not None else st.last_meter
    if readings.meter is not None:
        st.last_meter = readings.meter
    safe_mode = meter is None or now - meter.updated_at > config.meter_timeout
    power_w = meter.power_w if meter is not None else (st.last_power_w or 0.0)

    _advance_window(st, now, start, window, local_now.tzinfo)
    month = _month(config, st, meter, local_now, start, prev_step)
    energy = _energy_so_far(st, meter, now, start)
    st.last_step_at = now
    st.last_power_w = power_w
    st.safe_mode = safe_mode

    left = time_left(now, window)
    usable = month.budget_kwh - config.budget.safety_margin_kwh  # B3
    projected = projected_use_kwh(energy, power_w, left)
    headroom = headroom_kwh(usable, projected)
    allowed = allowed_power_w(usable, energy, left)

    excluded = frozenset(c.id for c in config.chargers if st.charger(c.id).excluded)
    managed = {  # C18: an excluded charger is left alone and counts as house load (K2).
        c.id: readings.chargers[c.id]
        for c in config.chargers
        if c.id in readings.chargers
        and _is_online(readings.chargers[c.id])
        and c.id not in excluded
        and st.enabled
    }
    _log_limit_changes(config, st, readings, managed, now)
    commands: list[Command] = []
    items = classify(
        config, st, readings.loads, readings.thermostats, now, start + window, commands
    )
    # K2, K7: offline chargers, and loads the addon may not touch now, count as house load.
    controlled_w = sum(r.power_w for r in managed.values())
    controlled_w += sum(i.power_w for i in items if i.controllable)
    house = house_load_w(power_w, controlled_w)

    if headroom > 0:
        st.headroom_positive_since = st.headroom_positive_since or now
    else:
        st.headroom_positive_since = None

    used_a: dict[str, float] = {}
    for charger in config.chargers:
        reading = readings.chargers.get(charger.id)
        if charger.id in excluded and charger.circuit_id is not None and reading is not None:
            used = reading.power_w / _w_per_a(st, charger)
            used_a[charger.circuit_id] = used_a.get(charger.circuit_id, 0.0) + used
    ctx = _Context(
        config, now, projected, headroom, left, safe_mode, month.budget_kwh, excluded, used_a
    )
    cars: dict[str, CarView] = {}
    plans: list[_Plan] = []
    nothing_left = False

    if not st.enabled:  # K8: let go of everything; keep counting the hours.
        _let_go(config, st, readings, items, now, commands, "Master switch off", config.chargers)
        for car in config.cars:
            cars[car.id] = _idle_car(car, st.car(car.id))
    else:
        _watch_restarts(config, st, readings, now)
        if excluded:
            chosen = [c for c in config.chargers if c.id in excluded]
            _let_go(config, st, readings, [], now, commands, "Excluded", chosen)
        nothing_left = _control(
            ctx,
            st,
            plans,
            cars,
            managed,
            items,
            allowed - house,
            local_now,
            prev_step,
            readings,
            commands,
        )
    if nothing_left and st.nothing_left_window != start:  # Control order step 5.
        st.nothing_left_window = start
        commands.append(Notify(f"Nothing more can be reduced: {ctx.against_budget()}"))

    _note_commands(st, commands, now)
    reasons = [c.reason for c in commands if not isinstance(c, Notify)]
    if reasons:
        st.last_reason = reasons[-1]

    views = {p.charger.id: _view(st, p.charger, p.view, p.target_a) for p in plans}
    for charger in config.chargers:
        if charger.id not in views and (not st.enabled or charger.id in excluded):
            views[charger.id] = _view(st, charger, "off" if not st.enabled else "excluded", 0)
    status = Status(
        window_start=start,
        window_end=start + window,
        energy_kwh=energy,
        projected_kwh=projected,
        budget_kwh=month.budget_kwh,
        headroom_kwh=headroom,
        headroom_w=allowed - power_w,
        house_w=house,
        safe_mode=safe_mode,
        chargers=views,
        cars=cars,
        loads={i.id: i.view for i in items if i.kind == "load"},
        thermostats={i.id: i.view for i in items if i.kind == "thermostat"},
        month=month,
        enabled=st.enabled,
    )
    return StepResult(st, tuple(commands), status)


def _view(st: ControlState, charger: ChargerConfig, state: str, allocated_a: int) -> ChargerView:
    cs = st.charger(charger.id)
    phases = phases_for(charger, st.circuit(circuit_id_of(charger)).phases, cs.phases_seen)
    return ChargerView(state, allocated_a, phases, cs.charge_now, cs.excluded)


def _control(
    ctx: _Context,
    st: ControlState,
    plans: list[_Plan],
    cars: dict[str, CarView],
    managed: dict[str, ChargerReading],
    items: list[Item],
    available_w: float,
    local_now: datetime,
    prev_step: datetime | None,
    readings: Readings,
    commands: list[Command],
) -> bool:
    """The control step proper, while the master switch is on. True when nothing is left."""
    config, now = ctx.config, ctx.now
    for order, charger in enumerate(config.chargers):
        reading = managed.get(charger.id)
        cs = st.charger(charger.id)
        if reading is None:
            _reset_raise(cs)
            continue
        seen = phases_seen(reading)
        on_three = st.circuit(circuit_id_of(charger)).phases == 3
        if seen is not None and reading.status is ChargerStatus.CHARGING and on_three:
            cs.phases_seen = seen  # On a circuit held to 1 phase it shows nothing of the car.
        plan = _Plan(charger, reading, cs, order, _w_per_a(st, charger))
        if charger.car_id is not None:
            car = config.car(charger.car_id)
            view, group, notice = _update_car(
                car, st.car(car.id), readings.cars.get(car.id), plan, ctx, local_now, prev_step
            )
            cars[car.id] = view
            plan.group = (
                group if config.at_risk_first or group != _GROUP_AT_RISK else (_GROUP_NORMAL)
            )
            if notice is not None:
                commands.append(notice)
        if cs.charge_now and charger.control_mode is ControlMode.FULL:
            plan.group = _GROUP_CHARGE_NOW  # C18; not in limits-only mode (O8).
        plans.append(plan)

    for car in config.cars:  # Cars at no online charger.
        if car.id not in cars:
            cars[car.id] = _idle_car(car, st.car(car.id))

    nothing_left = _decide(ctx, st, plans, items, available_w, local_now, commands)
    _safety_net(config, st, managed, now, commands)
    return nothing_left


# ---------------------------------------------------------------- month and budget


def _month(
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


# ---------------------------------------------------------------- energy this window


def _advance_window(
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


def _energy_so_far(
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


# ---------------------------------------------------------------- cars


def _update_car(
    car: CarConfig,
    cst: CarState,
    reading: CarReading | None,
    plan: _Plan,
    ctx: _Context,
    local_now: datetime,
    prev_step: datetime | None,
) -> tuple[CarView, int, Notify | None]:
    """Track one car's session, charge level and deadline (S2 to S12)."""
    now = ctx.now
    charger_reading = plan.reading
    connected = charger_reading.status is not ChargerStatus.DISCONNECTED
    if not connected:
        if cst.connected:
            cst.connected = False
            cst.deadline = DeadlineStatus.NO_PLAN.value
            cst.deadline_checked_at = None
        return _idle_car(car, cst), _GROUP_NORMAL, None

    if not cst.connected:  # S3: plug-in starts a session at the assumed charge.
        cst.connected = True
        cst.assumed_base_pct = car.assumed_soc_pct
        cst.delivered_kwh = cst.powered_kwh = 0.0
        cst.session_base_kwh = charger_reading.session_energy_kwh
        cst.miss_notified = False
        cst.target_reached_pct = None
        cst.deadline_checked_at = None
        cst.deadline = DeadlineStatus.ON_TRACK.value

    # S5: energy delivered this session, from the charger's power added up over time. The
    # session energy reading can lag by many minutes (probe, 0.0.4: none in 13 minutes of
    # charging), so it counts only when it is higher.
    if prev_step is not None:
        cst.powered_kwh += energy_kwh(charger_reading.power_w, now - prev_step)
    cst.delivered_kwh = cst.powered_kwh
    session = charger_reading.session_energy_kwh
    if session is not None:
        if cst.session_base_kwh is None or session < cst.session_base_kwh:
            cst.session_base_kwh = 0.0 if cst.session_base_kwh is not None else session
        cst.delivered_kwh = max(cst.powered_kwh, session - cst.session_base_kwh)

    # S4: a value written to the assumed entity starts again from there.
    if (
        reading is not None
        and reading.assumed_set_pct is not None
        and reading.assumed_set_at is not None
        and (cst.assumed_set_at is None or reading.assumed_set_at > cst.assumed_set_at)
    ):
        _rebase(cst, reading.assumed_set_pct, session)
        cst.assumed_set_at = reading.assumed_set_at

    real = real_soc(reading, now)
    if real is not None:  # S6: a fresh real value replaces the assumed one.
        _rebase(cst, real, session)
    base = cst.assumed_base_pct if cst.assumed_base_pct is not None else car.assumed_soc_pct
    soc = real if real is not None else assumed_soc(base, cst.delivered_kwh, car)
    # S7: the car decides when it is full. When the charger reports it done, nothing more is
    # needed this session, whatever the assumed charge says; the charge itself is not changed.
    done = charger_reading.status is ChargerStatus.DONE
    # S9: a real charge that reached the target keeps it reached through a small drop, such
    # as preheating before the car leaves. A new target or a larger drop starts again.
    if real is not None and real >= car.target_pct:
        cst.target_reached_pct = car.target_pct
    elif cst.target_reached_pct != car.target_pct or (
        real is not None and real < car.target_pct - TARGET_HYSTERESIS_PCT
    ):
        cst.target_reached_pct = None
    reached = cst.target_reached_pct is not None
    if reached and cst.deadline != DeadlineStatus.ON_TRACK.value:
        cst.deadline_checked_at = None  # Worked out again at once, now with nothing needed.
    needed = 0.0 if done or reached else energy_needed_kwh(soc, car)

    ready_by = next_at_or_after(car.ready_by, local_now)
    previous = DeadlineStatus(cst.deadline)
    if done:
        cst.deadline = DeadlineStatus.ON_TRACK.value
        cst.deadline_checked_at = None  # Worked out at once if the car starts again.
    elif cst.deadline_checked_at is None or now - cst.deadline_checked_at >= DEADLINE_CHECK:
        rating = _circuit_cap_a(ctx.config, plan.charger)
        status = deadline_status(
            needed,
            min_power_w=plan.charger.min_current_a * plan.w_per_a,
            max_power_w=min(plan.charger.max_current_a, rating) * plan.w_per_a,
            starts=charging_starts(car, local_now),
            ready_by=ready_by,
            previous=previous,
        )
        cst.deadline = status.value
        cst.deadline_checked_at = now
    deadline = DeadlineStatus(cst.deadline)

    notice = None
    if deadline is DeadlineStatus.WILL_MISS and not cst.miss_notified:  # S11: once.
        cst.miss_notified = True
        notice = Notify(
            f"{car.name} will miss {car.target_pct:.0f} % by {car.ready_by:%H:%M}: needs "
            f"{needed:.1f} kWh more, which {plan.charger.name} cannot deliver in time"
        )

    # S7: an assumed charge never ends a session; a real one at target, or the car itself
    # stopping (the charger reports done), lowers the car.
    if done or reached or (real is not None and needed <= 0):
        group = _GROUP_SATISFIED
    elif deadline in (DeadlineStatus.AT_RISK, DeadlineStatus.WILL_MISS):
        group = _GROUP_AT_RISK
    else:
        group = _GROUP_NORMAL
    plan.extra["car"] = car
    view = CarView(
        soc_pct=soc,
        soc_is_real=real is not None,
        energy_needed_kwh=needed,
        finish_at=finish_at(needed, charger_reading.power_w, local_now),
        deadline=deadline,
        ready_by=ready_by,
    )
    return view, group, notice


def _rebase(cst: CarState, soc_pct: float, session: float | None) -> None:
    cst.assumed_base_pct = soc_pct
    cst.delivered_kwh = cst.powered_kwh = 0.0
    if session is not None:
        cst.session_base_kwh = session


def _idle_car(car: CarConfig, cst: CarState) -> CarView:
    del car
    return CarView(
        soc_pct=cst.assumed_base_pct,
        soc_is_real=False,
        energy_needed_kwh=0.0,
        finish_at=None,
        deadline=DeadlineStatus.NO_PLAN,
        ready_by=None,
    )


# ---------------------------------------------------------------- chargers


def _decide_phases(
    ctx: _Context,
    st: ControlState,
    deciding: list[_Plan],
    blocks: list[Block],
    available_w: float,
    ratings: dict[str, float],
    early: list[Command],
    late: list[Command],
) -> None:
    """C8 to C10: move switchable circuits between 1 and 3 phases.

    A circuit drops to 1 phase when none of its chargers keeps its minimum on 3 phases but
    one would on 1 phase, so a charger is paused only after the circuit went to 1 phase. It
    returns to 3 phases once one of them has fitted on 3 phases for 5 minutes. A circuit
    changes phase at most once every 10 minutes.
    """
    config, now = ctx.config, ctx.now
    switchable = [c for c in circuits(config) if c.switchable]
    if not switchable:
        return
    phases = {c.id: st.circuit(c.id).phases for c in circuits(config)}

    def trial(test: dict[str, int]) -> dict[str, int]:
        claims = [
            replace(
                p.claim,
                w_per_a=watts_per_amp(
                    phases_for(p.charger, test[circuit_id_of(p.charger)], p.cs.phases_seen),
                    p.charger.voltage,
                ),
            )
            for p in deciding
            if p.claim is not None
        ]
        blocks_first = config.shed_after_pause
        return share(claims, blocks, available_w, ratings, blocks_first=blocks_first)[0]

    shares = trial(phases)
    for circuit in switchable:
        cst = st.circuit(circuit.id)
        members = [p for p in deciding if circuit_id_of(p.charger) == circuit.id]
        may_change = cst.phase_changed_at is None or now - cst.phase_changed_at >= (
            PHASE_CHANGE_GAP
        )
        minimum = min((p.charger.min_current_a for p in members), default=0)
        if any(c.id in ctx.excluded for c in circuit.chargers):
            # C18: an excluded charger is left alone, so its circuit is not held on 1 phase.
            if cst.phases == 1 and may_change:
                reason = f"{circuit.name} back to 3 phases: a charger on it is excluded"
                _switch(ctx, st, circuit, 3, members, late, reason)
                phases[circuit.id] = 3
            continue
        if cst.phases == 3:
            cst.three_fits_since = None
            if not members or any(shares[p.charger.id] >= p.charger.min_current_a for p in members):
                continue
            on_one = trial({**phases, circuit.id: 1})
            if may_change and any(on_one[p.charger.id] >= p.charger.min_current_a for p in members):
                reason = (
                    f"{circuit.name} switched to 1 phase: {minimum} A on 3 phases does not fit, "
                    f"{ctx.against_budget()}"
                )
                _switch(ctx, st, circuit, 1, members, early, reason)
                phases[circuit.id] = 1
        else:
            on_three = trial({**phases, circuit.id: 3})
            fits = not members or any(
                on_three[p.charger.id] >= p.charger.min_current_a for p in members
            )
            cst.three_fits_since = _since(cst.three_fits_since, now, fits)
            held = cst.three_fits_since is not None and now - cst.three_fits_since >= PHASE_UP_HOLD
            if held and may_change:
                reason = (
                    f"{circuit.name} back to 3 phases: room for {minimum} A on 3 phases "
                    f"for {int(PHASE_UP_HOLD.total_seconds() // 60)} min"
                )
                _switch(ctx, st, circuit, 3, members, late, reason)
                phases[circuit.id] = 3


def _switch(
    ctx: _Context,
    st: ControlState,
    circuit: Circuit,
    phases: int,
    members: list[_Plan],
    commands: list[Command],
    reason: str,
) -> None:
    """Move one circuit to 1 or 3 phases and send its circuit limit (C8)."""
    cst = st.circuit(circuit.id)
    cst.phases, cst.phase_changed_at, cst.three_fits_since = phases, ctx.now, None
    for charger in circuit.chargers:
        st.charger(charger.id).phases_seen = None  # What was seen was on the other phases.
    for plan in members:
        plan.w_per_a = _w_per_a(st, plan.charger)
    via = members[0].charger.id if members else circuit.chargers[0].id
    command = circuit_command(ctx.config, circuit, cst, ctx.now, via, reason)
    if command is not None:
        commands.append(command)


def _w_per_a(st: ControlState, charger: ChargerConfig) -> float:
    """C11: watts per ampere on the phases the charger runs on now."""
    circuit_phases = st.circuit(circuit_id_of(charger)).phases
    phases = phases_for(charger, circuit_phases, st.charger(charger.id).phases_seen)
    return watts_per_amp(phases, charger.voltage)


def _watch_restarts(
    config: ControlConfig, st: ControlState, readings: Readings, now: datetime
) -> None:
    """U9: a restart or a cable plugged in resets Easee's limits, so send them again."""
    for charger in config.chargers:
        cs = st.charger(charger.id)
        reading = readings.chargers.get(charger.id)
        online = reading is not None and _is_online(reading)
        why = None
        if cs.last_online is False and online:
            why = f"{charger.name} is back"
        elif (
            reading is not None
            and cs.last_status == ChargerStatus.DISCONNECTED.value
            and reading.status is not ChargerStatus.DISCONNECTED
        ):
            why = f"cable plugged in at {charger.name}"
            cs.phases_seen = None  # Another car, perhaps.
        elif (
            online
            and reading is not None
            and not cs.released
            and reading.reported_limit_a is None
            and cs.last_sent_a is not None
            and cs.last_sent_at is not None
            and now - cs.last_sent_at >= config.readback_wait
        ):
            why = f"{charger.name} lost its limit, as after a restart"
        if why is not None:
            st.circuit(circuit_id_of(charger)).resend_reason = why
            cs.last_sent_a, cs.resends = None, 0
        unplugged = (
            reading is not None
            and reading.status is ChargerStatus.DISCONNECTED
            and cs.last_status not in (None, ChargerStatus.DISCONNECTED.value)
        )
        if unplugged:
            cs.charge_now = False  # C18: charge now ends with the session.
        cs.last_online = online if reading is not None else cs.last_online
        if reading is not None:
            cs.last_status = reading.status.value


def _safety_net(
    config: ControlConfig,
    st: ControlState,
    managed: dict[str, ChargerReading],
    now: datetime,
    commands: list[Command],
) -> None:
    """U6 to U10: set, renew and resend the circuit limit of every circuit."""
    for circuit in circuits(config):
        if st.circuit(circuit.id).released:
            continue  # Let go of: every charger on it is excluded (C18).
        reachable = [c.id for c in circuit.chargers if c.id in managed]
        if not reachable:
            continue  # Nothing to send it through; it goes when a charger is back (U9).
        command = circuit_command(config, circuit, st.circuit(circuit.id), now, reachable[0])
        if command is not None:
            commands.append(command)


def _let_go(
    config: ControlConfig,
    st: ControlState,
    readings: Readings,
    items: list[Item],
    now: datetime,
    commands: list[Command],
    why: str,
    chargers: Sequence[ChargerConfig],
) -> None:
    """K8, C18: hand chargers, their circuits and shed loads back, once each.

    A circuit whose chargers are all let go gets its rating on all 3 phases with no time to
    live, so it does not fall to the offline limit. Each charger is resumed if the addon
    paused it, and gets its maximum current. Shed loads go back on and thermostats get their
    stored targets. Whatever cannot be reached now is handed back once it can.
    """
    ids = {c.id for c in chargers}
    reachable = {
        c.id
        for c in config.chargers
        if c.id in readings.chargers and _is_online(readings.chargers[c.id])
    }
    for circuit in circuits(config):
        cst = st.circuit(circuit.id)
        if cst.released or not all(c.id in ids for c in circuit.chargers):
            continue
        via = next((c.id for c in circuit.chargers if c.id in reachable), None)
        if via is None:
            continue
        if cst.phases != 3:
            cst.phases, cst.phase_changed_at = 3, now
            for c in circuit.chargers:
                st.charger(c.id).phases_seen = None
        cst.three_fits_since, cst.resend_reason, cst.released = None, None, True
        if cst.sent_a is None and not config.safety_net:
            continue  # U10: nothing was ever sent to it.
        full = (circuit.rating_a,) * 3
        commands.append(
            SetCircuitLimit(
                circuit.id,
                via,
                full,
                0,
                f"{why}: circuit limit for {circuit.name} released at "
                f"{'/'.join(str(a) for a in full)} A with no time to live",
            )
        )
        cst.sent_a, cst.sent_at = full, now
    for charger in chargers:
        cs = st.charger(charger.id)
        reading = readings.chargers.get(charger.id)
        if cs.released or charger.id not in reachable or reading is None:
            continue
        if not interval_elapsed(cs.last_sent_at, now, config.min_update_interval):
            continue  # U2: handed back at the next step that may send.
        if cs.paused_by_us and charger.control_mode is ControlMode.FULL:
            commands.append(ResumeCharger(charger.id, f"{why}: {charger.name} resumed"))
        top = charger.max_current_a
        if differs_from_reported(top, reading.reported_limit_a):
            commands.append(
                SetChargerLimit(
                    charger.id, top, f"{why}: {charger.name} set to its maximum {top} A"
                )
            )
        cs.paused_by_us, cs.paused_at, cs.released = False, None, True
        cs.last_sent_a, cs.last_sent_at, cs.resends = top, now, 0
        _reset_raise(cs)
    for item in items:
        if item.ss.shed:
            commands.append(restore(item, now, why.lower()))


def _is_online(reading: ChargerReading) -> bool:
    return reading.online and reading.status is not ChargerStatus.UNAVAILABLE


def _circuit_cap_a(config: ControlConfig, charger: ChargerConfig) -> int:
    """The most current a charger can get on its circuit."""
    if charger.circuit_id is None:
        return charger.max_current_a
    return math.floor(config.circuit(charger.circuit_id).rated_current_a + 1e-9)


def _since(started: datetime | None, now: datetime, condition: bool) -> datetime | None:
    """Keep a timer running while a condition holds."""
    if not condition:
        return None
    return started or now


def _decide(
    ctx: _Context,
    st: ControlState,
    plans: list[_Plan],
    items: list[Item],
    available_w: float,
    local_now: datetime,
    commands: list[Command],
) -> bool:
    """Share the power in the control order, then reduce from the bottom, restore from the top.

    Returns True when over budget with nothing left to reduce.
    """
    config, now = ctx.config, ctx.now
    claims: list[Claim] = []
    deciding: list[_Plan] = []
    for plan in plans:
        charger, reading, cs = plan.charger, plan.reading, plan.cs
        if cs.paused_by_us and reading.status is ChargerStatus.CHARGING:
            # Someone else resumed it; treat it as running. Only charging counts: Easee has
            # no paused status, and reports awaiting start after a pause (probe, 0.0.3).
            cs.paused_by_us = False
        if reading.status is ChargerStatus.DISCONNECTED:
            cs.paused_by_us = cs.limit_follows = False
        limit = current_limit_a(reading.reported_limit_a)  # No limit means 32 A.
        if cs.limit_follows and limit == cs.last_sent_a:
            cs.limit_follows = False  # The limit sent after the resume has arrived.
        limits_only = charger.control_mode is ControlMode.LIMITS_ONLY
        if limits_only and cs.paused_by_us and cs.seen_matching_a == 0 and limit != 0:
            # The charger had the addon's 0 A and another service changed it: that service
            # has taken over starting and stopping again (O6, O7).
            cs.paused_by_us, cs.paused_at = False, None
        _notice_other_service(charger, reading, cs, now, commands)
        waiting = reading.status in (ChargerStatus.CONNECTED, ChargerStatus.DONE)
        if limits_only and reading.status is ChargerStatus.CONNECTED and not cs.paused_by_us:
            # A car can stop for a few seconds and start again by itself (Høyre's did, often,
            # probe 0.0.6). As in full control, it counts as stopped only after a while.
            cs.not_drawing_since = _since(
                cs.not_drawing_since, now, reading.power_w < NOT_DRAWING_W
            )
            since = cs.not_drawing_since
            waiting = since is not None and now - since >= UNDER_DRAW_AFTER
        if limits_only and not cs.paused_by_us and limit < charger.min_current_a:
            # O4: a limit below the minimum that the addon did not set is the other service
            # stopping the charger (Tibber or Easee smart charging set 4 A at plug-in, probe
            # 0.0.4). It is left alone and gets no share until that service raises it.
            waiting = True
        if limits_only and waiting and not cs.paused_by_us:
            # O4, O5: another service decides when it charges. Until it does, the charger
            # holds its minimum, so charging begins low; it gets no share of the headroom.
            _reset_raise(cs)
            cs.under_draw_since = None
            plan.view = "done" if reading.status is ChargerStatus.DONE else "waiting"
            plan.held_a = reading.power_w / plan.w_per_a
            if not ctx.safe_mode:
                _standing_limit(ctx, plan, commands)
            continue
        if reading.status not in _ACTIVE and not cs.paused_by_us:
            _reset_raise(cs)  # C16: no car, done, or paused by someone else: no share.
            cs.under_draw_since = cs.not_drawing_since = None
            plan.view = "done" if reading.status is ChargerStatus.DONE else "idle"
            plan.held_a = reading.power_w / plan.w_per_a
            continue

        if ctx.safe_mode:
            plan.target_a = _safe_mode(ctx, charger, reading, cs, commands)
            plan.view = "paused" if cs.paused_by_us else "limited"
            continue

        car = plan.extra.get("car")
        waits = not (limits_only or cs.charge_now)  # O8, C18: no not-before time for these.
        if isinstance(car, CarConfig) and waits and not window_open(car, local_now):  # S12
            _reset_raise(cs)
            plan.view = "waiting"
            if not cs.paused_by_us:
                wait = f"waiting until {car.not_before:%H:%M}" if car.not_before else "waiting"
                _maybe_pause(ctx, charger, cs, limit, commands, f"{charger.name} paused: {wait}")
            plan.held_a = 0.0 if cs.paused_by_us else limit
            continue

        drawing_a = reading.power_w / plan.w_per_a
        running = not cs.paused_by_us
        cs.not_drawing_since = _since(
            cs.not_drawing_since, now, running and reading.power_w < NOT_DRAWING_W
        )
        cs.under_draw_since = _since(
            cs.under_draw_since,
            now,
            running and drawing_a < limit - UNDER_DRAW_TOLERANCE_A,
        )
        if cs.not_drawing_since is not None and now - cs.not_drawing_since >= UNDER_DRAW_AFTER:
            _reset_raise(cs)  # C16: a car that has stopped drawing gets no share.
            plan.view = "waiting"
            plan.held_a = drawing_a
            continue

        max_a = min(charger.max_current_a, _circuit_cap_a(config, charger))
        under = cs.under_draw_since is not None and now - cs.under_draw_since >= UNDER_DRAW_AFTER
        counted = limit
        if under:  # C16: counted at its real draw.
            counted = min(limit, math.ceil(drawing_a - 1e-9))
            max_a = max(charger.min_current_a, min(max_a, counted))
        plan.extra["counted_a"] = counted
        plan.extra["limit_a"] = limit
        plan.claim = Claim(
            charger.id,
            (plan.group, charger.priority),
            plan.order,
            plan.w_per_a,
            charger.min_current_a,
            max_a,
            charger.circuit_id,
        )
        claims.append(plan.claim)
        deciding.append(plan)

    ratings = {  # C18: what excluded chargers draw is not there to share.
        c.id: max(c.rated_current_a - ctx.circuit_used_a.get(c.id, 0.0), 0.0)
        for c in config.circuits
    }
    # K6: in safe mode loads and thermostats stay as they are.
    sheddable = [] if ctx.safe_mode else [i for i in items if i.controllable]
    blocks = [Block(i.id, i.shed_order, i.order, i.claim_w) for i in sheddable]
    late: list[Command] = []  # Sent after the charger limits: a move up to 3 phases.
    if not ctx.safe_mode:
        _decide_phases(ctx, st, deciding, blocks, available_w, ratings, commands, late)
    for plan in deciding:
        assert plan.claim is not None
        if plan.claim.w_per_a != plan.w_per_a:
            plan.claim = replace(plan.claim, w_per_a=plan.w_per_a)
    claims = [p.claim for p in deciding if p.claim is not None]
    shares, kept = share(claims, blocks, available_w, ratings, blocks_first=config.shed_after_pause)
    keep_order = sorted(deciding, key=lambda p: (p.group, p.charger.priority, p.order))

    raises: list[_Plan] = []
    for plan in reversed(keep_order):  # C14: reductions from the lowest rank up.
        plan.target_a = shares[plan.charger.id]
        counted = int(plan.extra["counted_a"])  # type: ignore[call-overload]
        if plan.cs.paused_by_us:
            plan.held_a = 0.0
            raises.append(plan)
        elif plan.target_a < plan.charger.min_current_a:
            does_not_fit = f"{plan.charger.min_current_a} A does not fit, {ctx.against_budget()}"
            if plan.charger.control_mode is ControlMode.LIMITS_ONLY:
                plan.held_a = _maybe_zero(ctx, plan, counted, commands, does_not_fit)  # O6
            else:
                plan.held_a = _maybe_pause(
                    ctx,
                    plan.charger,
                    plan.cs,
                    counted,
                    commands,
                    f"{plan.charger.name} paused: {does_not_fit}",
                )
        elif plan.target_a < counted:
            plan.held_a = _reduce(ctx, plan, commands)
        else:
            plan.held_a = counted
            raises.append(plan)

    held_w: dict[str, float] = {}
    for item in sorted(sheddable, key=lambda i: (i.shed_order, i.order)):  # L3: in order.
        if item.ss.shed:
            held_w[item.id] = 0.0
        elif item.id in kept:
            held_w[item.id] = item.power_w
        else:
            commands.append(shed(item, now, ctx.against_budget()))
            held_w[item.id] = 0.0

    spare_w = available_w - sum(p.held_a * p.w_per_a for p in plans) - sum(held_w.values())
    used_on: dict[str, float] = {}
    for p in plans:
        if p.charger.circuit_id is not None:
            used_on[p.charger.circuit_id] = used_on.get(p.charger.circuit_id, 0.0) + p.held_a
    # The restore order: resume paused chargers, raise at-risk chargers, restore loads and
    # thermostats (the last shed first), raise the rest; with K9 loads come first.
    item_phase = -1 if config.shed_after_pause else 2
    actions: list[tuple[tuple[int, int, int, int], _Plan | Item]] = []
    for plan in raises:
        phase = 0 if plan.cs.paused_by_us else 1 if plan.group <= AT_RISK_GROUP else 3
        actions.append(((phase, plan.group, plan.charger.priority, plan.order), plan))
    for item in sheddable:
        if item.ss.shed and item.id in kept:
            actions.append(((item_phase, 0, -item.shed_order, -item.order), item))
        else:
            item.ss.restore_since = None
    hours_left = max(ctx.left.total_seconds(), 60.0) / 3600.0
    margin_w = config.budget.safety_margin_kwh / hours_left * 1000.0

    items_blocked = False  # L3: restored strictly in reverse shed order.
    for _key, action in sorted(actions, key=lambda a: a[0]):
        if isinstance(action, Item):
            item = action
            # L4, T6: room for its power plus the safety margin, held for the increase hold.
            fits = spare_w >= item.claim_w + margin_w and may_restore(item, now)
            if items_blocked or not fits:
                item.ss.restore_since = None
                items_blocked = True
                continue
            item.ss.restore_since = item.ss.restore_since or now
            if now - item.ss.restore_since < config.increase_hold:
                items_blocked = True
                continue
            commands.append(restore(item, now, ctx.against_budget()))
            spare_w -= item.claim_w
            continue
        plan = action
        room_a = math.floor(max(spare_w, 0.0) / plan.w_per_a + 1e-9)
        if plan.charger.circuit_id is not None:
            circuit_room = ratings[plan.charger.circuit_id] - used_on[plan.charger.circuit_id]
            room_a = min(room_a, math.floor(circuit_room + 1e-9))
        before = plan.held_a
        if plan.cs.paused_by_us:
            plan.held_a = _maybe_resume(ctx, plan, min(plan.target_a, room_a), commands)
        else:
            limit = int(plan.extra["limit_a"])  # type: ignore[call-overload]
            reachable = min(plan.target_a, limit + room_a)
            plan.held_a = _maybe_raise(ctx, plan, reachable, limit, before, commands)
        spare_w -= (plan.held_a - before) * plan.w_per_a
        if plan.charger.circuit_id is not None:
            used_on[plan.charger.circuit_id] += plan.held_a - before

    for plan in deciding:
        if plan.cs.paused_by_us:
            plan.view = "paused"
        elif plan.view == "idle":
            at_max = plan.target_a >= min(plan.charger.max_current_a, plan.claim.max_a)  # type: ignore[union-attr]
            plan.view = "charging" if at_max else "limited"

    commands.extend(late)

    # Nothing left: over budget, nothing running or on, and no reduction sent this step
    # (a pause or a shed just sent has not shown in the meter yet).
    reduced = any(isinstance(c, PauseCharger | TurnOffLoad | SetThermostat) for c in commands)
    reduced = reduced or any(isinstance(c, SetChargerLimit) and c.urgent for c in commands)
    still_running = any(p.held_a > 0 for p in deciding)
    still_on = any(not i.ss.shed for i in sheddable)
    return ctx.over_budget and not ctx.safe_mode and not (reduced or still_running or still_on)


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
    """Note a limit sent, or with None a pause or resume.

    A pause sets the limit to 0 A and a resume to 32 A (C5), so after either the limit last
    sent no longer stands, and sending it again is not a resend (U4).
    """
    if value_a is None:
        cs.last_sent_a, cs.resends = None, 0
    else:
        cs.resends = cs.resends + 1 if cs.last_sent_a == value_a else 0
        cs.last_sent_a = value_a
    cs.limit_follows = False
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


def _reduce(ctx: _Context, plan: _Plan, commands: list[Command]) -> float:
    """Lower a charger to its share. Returns the current it is counted at afterwards."""
    charger, reading, cs, target = plan.charger, plan.reading, plan.cs, plan.target_a
    _reset_raise(cs)
    # U3: a reduction to stay under the budget goes at once, and so does the limit after a
    # resume, which Easee makes 32 A (C5).
    urgent = ctx.over_budget or cs.limit_follows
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
    return float(int(plan.extra["counted_a"]))  # type: ignore[call-overload]


def _maybe_raise(
    ctx: _Context,
    plan: _Plan,
    reachable: int,
    limit: int,
    counted: float,
    commands: list[Command],
) -> float:
    """Raise a charger towards its share after the hold (K4). Returns what it holds."""
    charger, reading, cs = plan.charger, plan.reading, plan.cs
    if reachable <= limit:
        _reset_raise(cs)
        return counted
    new = _track_raise(cs, ctx, reachable)
    if new is None or new <= limit:
        return counted
    if not _limit_allowed(cs, ctx, new, reading.reported_limit_a, urgent=False):
        return counted
    commands.append(
        SetChargerLimit(
            charger.id,
            new,
            f"{charger.name} raised from {limit} A to {new} A: {ctx.against_budget()}",
        )
    )
    _record_send(cs, new, ctx)
    _reset_raise(cs)
    return float(new)


def _maybe_pause(
    ctx: _Context,
    charger: ChargerConfig,
    cs: ChargerState,
    current: float,
    commands: list[Command],
    reason: str,
) -> float:
    """C12: less than the minimum is available, so the charger pauses. Returns what it holds."""
    _reset_raise(cs)
    now = ctx.now
    if not (
        ctx.over_budget or interval_elapsed(cs.last_sent_at, now, ctx.config.min_update_interval)
    ):
        return current
    commands.append(PauseCharger(charger.id, reason))
    cs.paused_by_us = True
    cs.paused_at = now
    _record_send(cs, None, ctx)
    return 0.0


def _maybe_zero(
    ctx: _Context, plan: _Plan, current: float, commands: list[Command], does_not_fit: str
) -> float:
    """O6: a limits-only charger is stopped with a 0 A limit, never a pause (O2).

    It counts as paused: it stays at 0 A for the minimum pause (O7) and is lifted, highest
    priority first, once there is room for its minimum.
    """
    charger, cs = plan.charger, plan.cs
    _reset_raise(cs)
    now = ctx.now
    if not (
        ctx.over_budget or interval_elapsed(cs.last_sent_at, now, ctx.config.min_update_interval)
    ):
        return current
    commands.append(
        SetChargerLimit(
            charger.id, 0, f"{charger.name} set to 0 A: {does_not_fit}", urgent=ctx.over_budget
        )
    )
    cs.paused_by_us = True
    cs.paused_at = now
    _record_send(cs, 0, ctx)
    return 0.0


def _standing_limit(ctx: _Context, plan: _Plan, commands: list[Command]) -> None:
    """O4: a limits-only charger with a car that is not charging holds its minimum.

    The limit is only ever lowered to the minimum. A lower one is the other service's stop.
    """
    charger, reading, cs = plan.charger, plan.reading, plan.cs
    low = charger.min_current_a
    if current_limit_a(reading.reported_limit_a) <= low:
        return
    if not _limit_allowed(cs, ctx, low, reading.reported_limit_a, urgent=False):
        return
    commands.append(
        SetChargerLimit(
            charger.id,
            low,
            f"{charger.name} held at {low} A while not charging, so charging started by "
            "another service begins low",
        )
    )
    _record_send(cs, low, ctx)


def _log_limit_changes(
    config: ControlConfig,
    st: ControlState,
    readings: Readings,
    managed: dict[str, ChargerReading],
    now: datetime,
) -> None:
    """O12: log each change of a managed charger's reported limit that the addon did not make.

    A change is the addon's own when it comes within OWN_CHANGE_WINDOW of the addon's last
    command to the charger and lands on a value that command explains: the limit it sent, 0 A
    after a pause or 32 A after a resume (C5). Unknown values are no change.
    """
    for charger in config.chargers:
        cs = st.charger(charger.id)
        reading = managed.get(charger.id)
        if reading is None or reading.reported_limit_a is None:
            cs.last_reported_a = None  # Not managed now, or unknown: start again from here.
            continue
        now_a = current_limit_a(reading.reported_limit_a)
        before, cs.last_reported_a = cs.last_reported_a, now_a
        if before is None or before == now_a:
            continue
        since = None if cs.last_command_at is None else now - cs.last_command_at
        if since is not None and since <= OWN_CHANGE_WINDOW and now_a in cs.expected_a:
            continue
        change = LimitChange(
            at=now,
            from_a=before,
            to_a=now_a,
            sent_a=cs.last_sent_a,
            status=reading.status.value,
            since_command_s=None if since is None else round(since.total_seconds(), 1),
            last_command=cs.last_command,
        )
        cs.limit_changes = (*cs.limit_changes, change)[-LIMIT_LOG_KEPT:]


def _note_commands(st: ControlState, commands: list[Command], now: datetime) -> None:
    """O12: remember the addon's last command to each charger and the values it explains."""
    explained: dict[str, list[int]] = {}
    last: dict[str, str] = {}
    for command in commands:
        if isinstance(command, SetChargerLimit):
            explained.setdefault(command.charger_id, []).append(command.current_a)
            last[command.charger_id] = f"limit {command.current_a} A"
        elif isinstance(command, PauseCharger):
            explained.setdefault(command.charger_id, []).append(0)
            last[command.charger_id] = "pause"
        elif isinstance(command, ResumeCharger):
            explained.setdefault(command.charger_id, []).append(EASEE_RESUME_A)
            last[command.charger_id] = "resume"
    for charger_id, values in explained.items():
        cs = st.charger(charger_id)
        cs.expected_a = tuple(values)
        cs.last_command, cs.last_command_at = last[charger_id], now


def _notice_other_service(
    charger: ChargerConfig,
    reading: ChargerReading,
    cs: ChargerState,
    now: datetime,
    commands: list[Command],
) -> None:
    """O11: the reported limit keeps moving away from the one sent, so someone else sets it.

    A change counts when the charger had reported the addon's limit and then reports
    another while the addon sent nothing new. Three in an hour, or giving up on re-sending
    (U4), tell the user once.
    """
    sent, reported = cs.last_sent_a, reading.reported_limit_a
    if cs.paused_by_us and charger.control_mode is ControlMode.FULL:
        cs.seen_matching_a = None  # Our pause sets 0 A and the resume 32 A (C5).
        return
    if sent is None or reported is None:
        return
    now_a = current_limit_a(reported)
    if now_a == sent:
        cs.seen_matching_a = sent
        return
    if cs.seen_matching_a == sent:  # It had our value and lost it.
        cs.seen_matching_a = None
        stopped = charger.control_mode is ControlMode.LIMITS_ONLY and now_a < charger.min_current_a
        if stopped:  # In limits-only mode the other service stops charging this way (O4).
            return
        if cs.foreign_since is None or now - cs.foreign_since > FOREIGN_CHANGE_PERIOD:
            cs.foreign_since, cs.foreign_changes = now, 0
        cs.foreign_changes += 1
    gave_up = cs.resends >= MAX_RESENDS
    if (gave_up or cs.foreign_changes >= FOREIGN_CHANGES) and not cs.other_service_noticed:
        cs.other_service_noticed = True
        commands.append(
            Notify(
                f"Another service keeps changing the limit of {charger.name}: Headroom set "
                f"{sent} A, the charger reports {now_a} A. Turn off load balancing in the "
                "other service (O10)."
            )
        )


def _maybe_resume(ctx: _Context, plan: _Plan, target: int, commands: list[Command]) -> float:
    """Resume a charger the addon paused, after its minimum pause (C17) and a steady hold."""
    charger, reading, cs = plan.charger, plan.reading, plan.cs
    now = ctx.now
    if target < charger.min_current_a:
        _reset_raise(cs)
        return 0.0
    new = _track_raise(cs, ctx, target)
    paused_long_enough = cs.paused_at is None or now - cs.paused_at >= ctx.config.min_pause
    if new is None or not paused_long_enough:
        return 0.0
    if charger.control_mode is ControlMode.LIMITS_ONLY:
        low = charger.min_current_a  # O7: back to the minimum; raised later as room allows.
        commands.append(
            SetChargerLimit(
                charger.id,
                low,
                f"{charger.name} limit lifted from 0 A to {low} A: room for it, "
                f"{ctx.against_budget()}",
            )
        )
        _record_send(cs, low, ctx)
        cs.paused_by_us, cs.paused_at = False, None
        _reset_raise(cs)
        return float(low) if reading.status is ChargerStatus.CHARGING else 0.0
    # Easee resumes by setting the dynamic limit to 32 A, and a pause sets it to 0 A (probe,
    # 0.0.4). A limit sent before the resume is overwritten; one sent straight after it
    # holds (probe 0.0.6: 32 A showed for 0.07 s, then the limit). It goes out at once, as a
    # reduction from 32 A (U3). Should the charger still report 32 A, the next step sends it
    # again, also at once.
    commands.append(
        ResumeCharger(
            charger.id,
            f"{charger.name} resumed: room for at least {charger.min_current_a} A, "
            f"{ctx.against_budget()}",
        )
    )
    _record_send(cs, None, ctx)
    if differs_from_reported(new, reading.reported_limit_a):  # U1; a lost pause keeps it.
        commands.append(
            SetChargerLimit(
                charger.id,
                new,
                f"{charger.name} set to {new} A after resuming, which Easee does at 32 A",
                urgent=True,
            )
        )
        _record_send(cs, new, ctx)
    else:
        cs.last_sent_a = new  # It already holds it, so the follow-up check can clear.
    cs.limit_follows = True  # Until the charger reports it, a resend goes at once.
    cs.paused_by_us = False
    cs.paused_at = None
    _reset_raise(cs)
    return float(new)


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
