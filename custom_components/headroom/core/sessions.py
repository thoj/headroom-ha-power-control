"""Car sessions at a charger: state of charge, energy needed and the deadline (S1 to S12)."""

from __future__ import annotations

from datetime import datetime

from .budget import energy_kwh
from .car import (
    assumed_soc,
    charging_starts,
    deadline_status,
    energy_needed_kwh,
    finish_at,
    next_at_or_after,
    real_soc,
)
from .const import DEADLINE_CHECK, NOT_DRAWING_W, TARGET_HYSTERESIS_PCT
from .model import CarConfig, CarReading, CarView, ChargerStatus, DeadlineStatus, Notify
from .plan import GROUP_AT_RISK, GROUP_NORMAL, GROUP_SATISFIED, Context, Plan, circuit_cap_a
from .state import CarState


def update_car(
    car: CarConfig,
    cst: CarState,
    reading: CarReading | None,
    plan: Plan,
    ctx: Context,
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
        return idle_car(car, cst), GROUP_NORMAL, None

    if not cst.connected:  # S3: plug-in starts a session at the assumed charge.
        cst.connected = True
        cst.assumed_base_pct = car.assumed_soc_pct
        cst.delivered_kwh = cst.powered_kwh = 0.0
        cst.session_base_kwh = charger_reading.session_energy_kwh
        cst.miss_notified = False
        cst.target_reached_pct = None
        cst.finished = False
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
        rebase_soc(cst, reading.assumed_set_pct, session)
        cst.assumed_set_at = reading.assumed_set_at

    real = real_soc(reading, now)
    if real is not None:  # S6: a fresh real value replaces the assumed one.
        rebase_soc(cst, real, session)
    base = cst.assumed_base_pct if cst.assumed_base_pct is not None else car.assumed_soc_pct
    soc = real if real is not None else assumed_soc(base, cst.delivered_kwh, car)
    # S7: the car decides when it is full. When the charger reports it done, nothing more is
    # needed this session, whatever the assumed charge says; the charge itself is not changed.
    # It stays done until the car is unplugged or draws power again, not when only the status
    # changes: on the real home, 2026-12-16, Tibber's 4 A turned Easee's "completed" back into
    # "awaiting start" at 06:39, and the finished Leaf, assumed at 69 %, was reported as
    # missing 80 % by 07:00.
    if charger_reading.status is ChargerStatus.DONE:
        cst.finished = True
    elif charger_reading.power_w >= NOT_DRAWING_W:
        cst.finished = False
    done = cst.finished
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
        rating = circuit_cap_a(ctx.config, plan.charger)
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
        group = GROUP_SATISFIED
    elif deadline in (DeadlineStatus.AT_RISK, DeadlineStatus.WILL_MISS):
        group = GROUP_AT_RISK
    else:
        group = GROUP_NORMAL
    plan.car = car
    view = CarView(
        soc_pct=soc,
        soc_is_real=real is not None,
        energy_needed_kwh=needed,
        finish_at=finish_at(needed, charger_reading.power_w, local_now),
        deadline=deadline,
        ready_by=ready_by,
    )
    return view, group, notice


def rebase_soc(cst: CarState, soc_pct: float, session: float | None) -> None:
    cst.assumed_base_pct = soc_pct
    cst.delivered_kwh = cst.powered_kwh = 0.0
    if session is not None:
        cst.session_base_kwh = session


def idle_car(car: CarConfig, cst: CarState) -> CarView:
    del car
    return CarView(
        soc_pct=cst.assumed_base_pct,
        soc_is_real=False,
        energy_needed_kwh=0.0,
        finish_at=None,
        deadline=DeadlineStatus.NO_PLAN,
        ready_by=None,
    )
