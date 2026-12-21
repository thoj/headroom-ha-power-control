"""The control step: readings and the time go in, commands come out (R3, R4).

Each step works out this window's energy and the power left for the rest of it, ranks the
chargers (at-risk cars first, then priority) and the loads and thermostats (shed order),
shares the power between them with ``share`` in the control order, then sends reductions
from the bottom of that order and restores from the top.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime

from .allocate import AT_RISK_GROUP, Block, Claim, share
from .budget import (
    allowed_power_w,
    headroom_kwh,
    house_load_w,
    projected_use_kwh,
    time_left,
    window_start,
)
from .car import (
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
    MAX_RESENDS,
    NOT_DRAWING_W,
    PHASE_CHANGE_GAP,
    PHASE_UP_HOLD,
    UNDER_DRAW_AFTER,
    UNDER_DRAW_TOLERANCE_A,
)
from .limiter import differs_from_reported, interval_elapsed, may_send
from .model import (
    CarView,
    ChargerConfig,
    ChargerReading,
    ChargerStatus,
    ChargerView,
    Command,
    ControlConfig,
    ControlMode,
    MeterReading,
    Notify,
    PauseCharger,
    Readings,
    ResumeCharger,
    SetChargerLimit,
    SetCircuitLimit,
    SetThermostat,
    Status,
    Stop,
    TurnOffLoad,
)
from .notices import notice_not_charging, notice_smart_charging
from .others import log_limit_changes, note_commands, notice_other_service
from .plan import (
    GROUP_AT_RISK,
    GROUP_CHARGE_NOW,
    GROUP_NORMAL,
    GROUP_SATISFIED,
    Context,
    Plan,
    circuit_cap_a,
)
from .sessions import idle_car, update_car
from .shed import Item, classify, may_restore, restore, shed
from .state import ChargerState, ControlState, Draw
from .window import advance_window, energy_so_far, update_month

_ACTIVE = (ChargerStatus.CHARGING, ChargerStatus.CONNECTED)


@dataclass(frozen=True)
class StepResult:
    """The outcome of one control step."""

    state: ControlState
    commands: tuple[Command, ...]
    status: Status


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

    advance_window(st, now, start, window, local_now.tzinfo)
    month = update_month(config, st, meter, local_now, start, prev_step)
    energy = energy_so_far(st, meter, now, start)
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
    log_limit_changes(config, st, readings, managed, now)
    commands: list[Command] = []
    items = classify(
        config, st, readings.loads, readings.thermostats, now, start + window, commands
    )
    # K2, K7: offline chargers, and loads the addon may not touch now, count as house load.
    house = _house_w(config, st, readings, meter, power_w, managed, items, now)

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
    ctx = Context(
        config, now, projected, headroom, left, safe_mode, month.budget_kwh, excluded, used_a
    )
    cars: dict[str, CarView] = {}
    plans: list[Plan] = []
    nothing_left = False

    if not st.enabled:  # K8: let go of everything; keep counting the hours.
        _let_go(config, st, readings, items, now, commands, "Master switch off", config.chargers)
        for car in config.cars:
            cars[car.id] = idle_car(car, st.car(car.id))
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
        notice_smart_charging(plans, commands)  # C19
        notice_not_charging(plans, cars, now, commands)  # S13
    if nothing_left and st.nothing_left_window != start:  # Control order step 5.
        st.nothing_left_window = start
        commands.append(Notify(f"Nothing more can be reduced: {ctx.against_budget()}"))

    note_commands(config, st, commands, now)
    # A routine renewal is logged, but would push the last real action out of sight (N4).
    reasons = [
        c.reason
        for c in commands
        if not isinstance(c, Notify) and not (isinstance(c, SetCircuitLimit) and c.routine)
    ]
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
    ctx: Context,
    st: ControlState,
    plans: list[Plan],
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
        plan = Plan(charger, reading, cs, order, _w_per_a(st, charger))
        if charger.car_id is not None:
            car = config.car(charger.car_id)
            view, group, notice = update_car(
                car, st.car(car.id), readings.cars.get(car.id), plan, ctx, local_now, prev_step
            )
            cars[car.id] = view
            plan.group = group if config.at_risk_first or group != GROUP_AT_RISK else (GROUP_NORMAL)
            if notice is not None:
                commands.append(notice)
        if cs.charge_now and charger.control_mode is ControlMode.FULL:
            plan.group = GROUP_CHARGE_NOW  # C18; not in limits-only mode (O8).
        plans.append(plan)

    for car in config.cars:  # Cars at no online charger.
        if car.id not in cars:
            cars[car.id] = idle_car(car, st.car(car.id))

    nothing_left = _decide(ctx, st, plans, items, available_w, local_now, commands)
    _safety_net(config, st, managed, now, commands)
    return nothing_left


# ---------------------------------------------------------------- chargers


def _decide_phases(
    ctx: Context,
    st: ControlState,
    deciding: list[Plan],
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
    ctx: Context,
    st: ControlState,
    circuit: Circuit,
    phases: int,
    members: list[Plan],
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
        if cs.paused_by_us and charger.stop is Stop.PAUSE:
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


def _house_w(
    config: ControlConfig,
    st: ControlState,
    readings: Readings,
    meter: MeterReading | None,
    power_w: float,
    managed: Mapping[str, ChargerReading],
    items: Sequence[Item],
    now: datetime,
) -> float:
    """K2: the meter less what the addon's chargers and loads drew when it was read.

    The meter reports every 10 s or so, the chargers and switches as they change. A draw that
    changed after the meter's sample is not set against it: the draw from before the change
    is. Whether it changed after is told by the entities' own times where they give them,
    and otherwise by which step first saw each. On the real home at 22:00 on 2026-12-17, and
    again at 20:37 on 2026-12-18, another service stopped the car and the charger read 0 W
    just after the meter's sample: the car's 7 to 9 kW looked like house load for a step, and
    Venstre was paused for nothing.
    """
    now_w: dict[str, tuple[float, bool, datetime | None]] = {}
    for charger in config.chargers:
        if (r := readings.chargers.get(charger.id)) is not None:
            now_w[f"charger:{charger.id}"] = (r.power_w, charger.id in managed, r.power_changed_at)
    for item in items:
        source = (readings.loads if item.kind == "load" else readings.thermostats).get(item.id)
        changed_at = source.power_changed_at if source is not None else None
        now_w[f"{item.kind}:{item.id}"] = (item.power_w, item.controllable, changed_at)
    draws: dict[str, Draw] = {}
    for key, (watts, counted, changed_at) in now_w.items():
        last = st.draws.get(key)
        if last is None:
            draws[key] = Draw(watts, counted, watts, counted)
        elif watts != last.power_w:
            draws[key] = Draw(watts, counted, last.power_w, last.counted, changed_at, now)
        else:
            draws[key] = last._replace(counted=counted)
    st.draws = draws
    if meter is None:
        return house_load_w(power_w, sum(d.power_w for d in draws.values() if d.counted))
    read_at = meter.updated_at
    seen = st.meter_seen
    if seen is None or seen[0] != read_at:
        seen = st.meter_seen = (read_at, now)
    seen_at = seen[1]

    def when_read(draw: Draw) -> float:
        """What the meter's sample has of this draw, if the addon counts it out."""
        if draw.seen_at is None:
            after = False
        elif draw.changed_at is not None:  # The entity's own time for the change.
            after = read_at < draw.changed_at
        else:
            after = seen_at < draw.seen_at
        if after:
            return draw.before_w if draw.before_counted else 0.0
        return draw.power_w if draw.counted else 0.0

    return house_load_w(power_w, sum(when_read(d) for d in draws.values()))


def _is_online(reading: ChargerReading) -> bool:
    return reading.online and reading.status is not ChargerStatus.UNAVAILABLE


def _since(started: datetime | None, now: datetime, condition: bool) -> datetime | None:
    """Keep a timer running while a condition holds."""
    if not condition:
        return None
    return started or now


def _decide(
    ctx: Context,
    st: ControlState,
    plans: list[Plan],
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
    deciding: list[Plan] = []
    held_on: dict[str, float] = {}  # C23: current held by done chargers, per circuit.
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
        notice_other_service(charger, reading, cs, now, commands)
        if (
            reading.status is ChargerStatus.CONNECTED
            and plan.group == GROUP_SATISFIED
            and not cs.paused_by_us
            and reading.power_w < NOT_DRAWING_W
        ):
            # C16, S7: a car that is done or at its target, and draws nothing, is done even
            # when the charger calls it waiting again. On the real home, at 00:59 on
            # 2026-12-18, Easee turned the full Tesla's "completed" into "awaiting start", and
            # the room kept for it to start shed the dehumidifier. If the car starts drawing
            # it is a charging car again, and shares as before.
            reading = plan.reading = replace(reading, status=ChargerStatus.DONE)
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
            if reading.status is ChargerStatus.DONE and charger.circuit_id in _shared(config):
                held = _hold_done(ctx, plan, commands)
                held_on[charger.circuit_id] = held_on.get(charger.circuit_id, 0.0) + held
            continue

        if ctx.safe_mode:
            plan.target_a = _safe_mode(ctx, charger, reading, cs, commands)
            plan.view = "paused" if cs.paused_by_us else "limited"
            continue

        car = plan.car
        # O8, C18, G4: no not-before time in limits-only mode, with charge now, or for a
        # charger that cannot be paused.
        waits = charger.stop is Stop.PAUSE and not cs.charge_now
        if car is not None and waits and not window_open(car, local_now):  # S12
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

        max_a = min(charger.max_current_a, circuit_cap_a(config, charger))
        under = cs.under_draw_since is not None and now - cs.under_draw_since >= UNDER_DRAW_AFTER
        counted = limit
        if under:  # C16: counted at its real draw.
            counted = min(limit, math.ceil(drawing_a - 1e-9))
            max_a = max(charger.min_current_a, min(max_a, counted))
        plan.counted_a, plan.limit_a = counted, limit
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

    ratings = {  # C18: what excluded chargers draw is not there to share; C23: nor held.
        c.id: max(
            c.rated_current_a - ctx.circuit_used_a.get(c.id, 0.0) - held_on.get(c.id, 0.0), 0.0
        )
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

    raises: list[Plan] = []
    for plan in reversed(keep_order):  # C14: reductions from the lowest rank up.
        plan.target_a = shares[plan.charger.id]
        counted = plan.counted_a
        if plan.cs.paused_by_us:
            plan.held_a = 0.0
            raises.append(plan)
        elif plan.target_a < plan.charger.min_current_a:
            does_not_fit = f"{plan.charger.min_current_a} A does not fit, {ctx.against_budget()}"
            if plan.charger.stop is Stop.HOLD:  # G4: it cannot stop, so it holds its minimum.
                plan.holding, plan.target_a = True, plan.charger.min_current_a
                plan.held_a = _reduce(ctx, plan, commands) if plan.target_a < counted else counted
            elif plan.charger.stop is Stop.ZERO:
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
    actions: list[tuple[tuple[int, int, int, int], Plan | Item]] = []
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
            limit = plan.limit_a
            reachable = min(plan.target_a, limit + room_a)
            plan.held_a = _maybe_raise(ctx, plan, reachable, limit, before, commands)
        spare_w -= (plan.held_a - before) * plan.w_per_a
        if plan.charger.circuit_id is not None:
            used_on[plan.charger.circuit_id] += plan.held_a - before

    for plan in deciding:
        if plan.cs.paused_by_us:
            plan.view = "paused"
        elif plan.view == "idle":
            assert plan.claim is not None  # Every charger deciding this step has a claim.
            at_max = plan.target_a >= min(plan.charger.max_current_a, plan.claim.max_a)
            plan.view = "charging" if at_max else "limited"

    commands.extend(late)

    # Nothing left: over budget, nothing running or on, and no reduction sent this step
    # (a pause or a shed just sent has not shown in the meter yet).
    reduced = any(isinstance(c, PauseCharger | TurnOffLoad | SetThermostat) for c in commands)
    reduced = reduced or any(isinstance(c, SetChargerLimit) and c.urgent for c in commands)
    still_running = any(p.held_a > 0 and not p.holding for p in deciding)
    still_on = any(not i.ss.shed for i in sheddable)
    return ctx.over_budget and not ctx.safe_mode and not (reduced or still_running or still_on)


def _reset_raise(cs: ChargerState) -> None:
    cs.raise_since = None
    cs.raise_floor_a = None


def _track_raise(cs: ChargerState, ctx: Context, target_a: int) -> int | None:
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


def _record_send(cs: ChargerState, value_a: int | None, ctx: Context) -> None:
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
    cs: ChargerState, ctx: Context, value_a: int, reported: float | None, *, urgent: bool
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


def _reduce(ctx: Context, plan: Plan, commands: list[Command]) -> float:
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
    return float(plan.counted_a)


def _maybe_raise(
    ctx: Context,
    plan: Plan,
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
    ctx: Context,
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
    ctx: Context, plan: Plan, current: float, commands: list[Command], does_not_fit: str
) -> float:
    """O6, G4: a limits-only charger is stopped with a 0 A limit, never a pause (O2), and so
    is a charger that cannot be paused.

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


def _shared(config: ControlConfig) -> set[str]:
    """The circuits with more than one charger on them."""
    ids = [c.circuit_id for c in config.chargers if c.circuit_id is not None]
    return {i for i in ids if ids.count(i) > 1}


def _hold_done(ctx: Context, plan: Plan, commands: list[Command]) -> float:
    """C23: a charger whose car is done holds only its minimum of a shared circuit.

    Easee keeps a charger's share of the circuit up to its dynamic limit even when its car is
    done: on the real home, 2026-12-16, Høyre's finished Leaf kept 20 A of the 20 A circuit all
    night, and Venstre offered the Tesla 0 A until Høyre's share dropped. Returns the current
    the charger keeps of the circuit.
    """
    charger, reading, cs = plan.charger, plan.reading, plan.cs
    low = charger.min_current_a
    limit = current_limit_a(reading.reported_limit_a)
    if limit <= low or ctx.safe_mode:
        return float(min(limit, low))
    if _limit_allowed(cs, ctx, low, reading.reported_limit_a, urgent=True):
        commands.append(
            SetChargerLimit(
                charger.id,
                low,
                f"{charger.name} lowered from {limit} A to {low} A: its car is done, so the rest "
                "of the circuit is free for the other chargers",
                urgent=True,
            )
        )
        _record_send(cs, low, ctx)
    return float(low)


def _standing_limit(ctx: Context, plan: Plan, commands: list[Command]) -> None:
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


def _maybe_resume(ctx: Context, plan: Plan, target: int, commands: list[Command]) -> float:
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
    if charger.stop is Stop.ZERO:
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
    # again, also at once. A type whose resume leaves the limit alone gets it only if needed.
    commands.append(
        ResumeCharger(
            charger.id,
            f"{charger.name} resumed: room for at least {charger.min_current_a} A, "
            f"{ctx.against_budget()}",
        )
    )
    _record_send(cs, None, ctx)
    resume_a = charger.traits.limit_after_resume_a
    if differs_from_reported(new, reading.reported_limit_a):  # U1; a lost pause keeps it.
        why = f", which it does at {resume_a} A" if resume_a is not None else ""
        commands.append(
            SetChargerLimit(
                charger.id,
                new,
                f"{charger.name} set to {new} A after resuming{why}",
                urgent=True,
            )
        )
        _record_send(cs, new, ctx)
    else:
        cs.last_sent_a = new  # It already holds it, so the follow-up check can clear.
    cs.limit_follows = resume_a is not None  # Until it reports the limit, a resend goes at once.
    cs.paused_by_us = False
    cs.paused_at = None
    _reset_raise(cs)
    return float(new)


def _safe_mode(
    ctx: Context,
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
