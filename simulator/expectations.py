"""Scenario expectations, checked once a run is over (docs/Simulation.md, "Scenarios")."""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any

from custom_components.headroom.core import (
    PauseCharger,
    SetChargerLimit,
    SetThermostat,
    TurnOffLoad,
    TurnOnLoad,
)
from custom_components.headroom.core.budget import time_left, window_start

from .recorder import Figures, Recorder
from .rules import REACTION_ALLOWANCE
from .scenario import resolve_time, slug

if TYPE_CHECKING:
    from .runner import _World


def check_expectations(world: _World, recorder: Recorder, figures: Figures) -> list[str]:
    """Check a scenario's ``expect`` block. Returns one message per failed expectation."""
    expect: dict[str, Any] = world.scenario.expect
    failures: list[str] = []
    known = {
        "highest_hour_kwh",
        "hours_over_budget",
        "car_ready",
        "max_charger_updates",
        "reduction_within_s",
        "restored_after_peak",
        "no_increase_in_last_minutes",
        "max_pauses",
        "priority_respected",
        "equal_split",
        "circuit_limits_kept",
        "notified",
        "not_notified",
        "no_charging_before",
        "car_full",
        "min_energy_to_car",
        "shed_order_kept",
        "thermostat_target_at_end",
        "nothing_left_notified",
        "max_notifications_per_hour",
        "left_alone",
        "pause_before_shed",
        "nothing_off_at_end",
        "min_sheds",
        "month_average_at_most",
        "budget_at",
        "budget_reached",
        "highest_hour_at_least",
        "min_phase_changes",
        "max_phase_changes",
        "offline_limit_reached",
        "limits_resent_after_restart",
        "max_circuit_updates",
        "sent_reason",
        "current_at",
        "no_commands_to",
    }
    for key in set(expect) - known:
        failures.append(f"unknown expectation {key!r}")

    if (
        "highest_hour_kwh" in expect
        and figures.highest_hour_kwh > expect["highest_hour_kwh"] + 1e-6
    ):
        failures.append(
            f"highest hour {figures.highest_hour_kwh:.3f} kWh is above "
            f"{expect['highest_hour_kwh']} kWh"
        )
    if "hours_over_budget" in expect and figures.hours_over_budget != expect["hours_over_budget"]:
        failures.append(
            f"{figures.hours_over_budget} hours over budget, expected {expect['hours_over_budget']}"
        )
    if expect.get("car_ready"):
        for cid, met in figures.deadlines_met.items():
            if not met:
                car = world.cars[cid]
                failures.append(
                    f"{cid}: car at {car.soc_pct:.1f} % was not at {car.target_pct:.0f} % by "
                    f"{car.ready_by}"
                )
    if "max_charger_updates" in expect:
        failures += _check_updates(world, recorder, expect["max_charger_updates"])
    if "reduction_within_s" in expect:
        failures += _check_reduction(world, recorder, float(expect["reduction_within_s"]))
    if expect.get("restored_after_peak"):
        failures += _check_restored(world, recorder)
    changes = _phase_changes(recorder)
    if len(changes) < int(expect.get("min_phase_changes", 0)):
        failures.append(
            f"{len(changes)} phase changes, expected at least {expect['min_phase_changes']}"
        )
    if "max_phase_changes" in expect and len(changes) > int(expect["max_phase_changes"]):
        failures.append(f"{len(changes)} phase changes: {changes}")
    if "max_circuit_updates" in expect and len(recorder.circuit_sent) > int(
        expect["max_circuit_updates"]
    ):
        failures.append(f"{len(recorder.circuit_sent)} circuit limit updates sent")
    if expect.get("offline_limit_reached"):
        failures += _check_offline(world)
    if expect.get("limits_resent_after_restart"):
        failures += _check_resent(world, recorder)
    for text in expect.get("sent_reason", []):
        reasons = [s.command.reason for s in recorder.sent] + [
            c.reason for _, c in recorder.circuit_sent
        ]
        reasons += [command for r in recorder.rows for command in r.commands]
        if not any(str(text) in reason for reason in reasons):
            failures.append(f"no command with a reason containing {text!r}")
    for check in expect.get("current_at", []):
        failures += _check_current_at(world, recorder, check)
    for check in expect.get("no_commands_to", []):
        after = resolve_time(check["after"], world.scenario.start, world.scenario.tz)
        cid = slug(str(check["charger"]))
        late = [s for s in recorder.sent if s.time >= after and s.command.charger_id == cid]
        failures += [f"{s.time}: {cid} was sent {s.command.reason}" for s in late]
    if "max_pauses" in expect:
        pauses = [s for s in recorder.sent if isinstance(s.command, PauseCharger)]
        if len(pauses) > int(expect["max_pauses"]):
            failures += [f"{s.time}: unexpected pause: {s.command.reason}" for s in pauses]
    if "no_increase_in_last_minutes" in expect:
        failures += _check_tail(world, recorder, float(expect["no_increase_in_last_minutes"]))
    if expect.get("priority_respected"):
        failures += _check_priority(world, recorder)
    if expect.get("equal_split"):
        failures += _check_equal_split(world, recorder)
    if expect.get("circuit_limits_kept"):
        failures += _check_circuits(world, recorder)
    if "notified" in expect:
        text = str(expect["notified"])
        if not any(text in message for _, message in recorder.notifications):
            failures.append(f"no notification containing {text!r}")
    if expect.get("not_notified") and recorder.notifications:
        failures += [f"{at}: unexpected notification: {m}" for at, m in recorder.notifications]
    for name, clock in dict(expect.get("no_charging_before", {})).items():
        # A car draws from the moment it is plugged in until the pause takes effect.
        until = resolve_time(clock, world.scenario.start, world.scenario.tz)
        cid = slug(name)
        early = [r.time for r in recorder.rows if r.time < until and r.chargers[cid].current_a]
        if len(early) * world.scenario.tick > REACTION_ALLOWANCE:
            failures.append(f"{name} charged at {early[-1]}, before {until}")
    for name, kwh in dict(expect.get("min_energy_to_car", {})).items():
        got = recorder.energy_to_car_kwh.get(slug(name), 0.0)
        if got < float(kwh):
            failures.append(f"{name}: car got {got:.1f} kWh, less than {kwh} kWh")
    if expect.get("shed_order_kept"):
        failures += _check_shed_order(world, recorder)
    for name, target in dict(expect.get("thermostat_target_at_end", {})).items():
        room = world.rooms[slug(name)]
        if abs(room.target_c - float(target)) > 0.01:
            failures.append(f"{name}: target {room.target_c:.1f} °C at the end, not {target}")
    if expect.get("nothing_left_notified") and not any(
        "Nothing more can be reduced" in m for _, m in recorder.notifications
    ):
        failures.append("no notification that nothing more can be reduced")
    if "max_notifications_per_hour" in expect:
        per_hour: dict[datetime, int] = {}
        for at, message in recorder.notifications:
            if "Nothing more" not in message:
                continue
            hour = at.replace(minute=0, second=0, microsecond=0)
            per_hour[hour] = per_hour.get(hour, 0) + 1
        worst = max(per_hour.values(), default=0)
        if worst > int(expect["max_notifications_per_hour"]):
            failures.append(f"{worst} notifications in one hour: {recorder.notifications}")
    for spec in expect.get("left_alone", []):
        iid = slug(spec["name"])
        since = resolve_time(spec["from"], world.scenario.start, world.scenario.tz)
        until = window_start(since, world.config.budget.window) + world.config.budget.window
        touched = [
            (at, c.reason)
            for at, c in recorder.shed_sent
            if since <= at < until and _item_id(c) == iid
        ]
        if touched:
            failures.append(f"{spec['name']} changed after a person stepped in: {touched}")
    if expect.get("pause_before_shed"):
        paused_at = [x.time for x in recorder.sent if isinstance(x.command, PauseCharger)]
        shed_at = [at for at, c in recorder.shed_sent if _is_shed(c, world)]
        if not paused_at or not shed_at:
            failures.append("expected both a pause and a shed")
        elif shed_at[0] < paused_at[0]:
            failures.append(f"load shed at {shed_at[0]} before the first pause at {paused_at[0]}")
    if "min_sheds" in expect:
        count = sum(1 for _, c in recorder.shed_sent if _is_shed(c, world))
        if count < int(expect["min_sheds"]):
            failures.append(f"{count} loads shed, expected at least {expect['min_sheds']}")
    if expect.get("nothing_off_at_end"):
        failures += [
            f"{lid} still off at the end"
            for lid, sw in world.switches.items()
            if sw.off_by == "addon"
        ]
        failures += [
            f"{tid} still turned down at the end"
            for tid, room in world.rooms.items()
            if room.down_by_addon_since is not None
        ]
    for key, most in dict(expect.get("month_average_at_most", {})).items():
        average = recorder.month_averages.get(str(key), 0.0)
        if average > float(most) + 1e-6:
            failures.append(f"{key}: three-peak average {average:.3f} kWh, above {most}")
    for spec in expect.get("budget_at", []):
        at = resolve_time(spec["at"], world.scenario.start, world.scenario.tz)
        row = next((r for r in recorder.rows if r.time >= at), None)
        if row is None or abs(row.budget_kwh - float(spec["kwh"])) > 0.01:
            seen = None if row is None else round(row.budget_kwh, 3)
            failures.append(f"budget at {spec['at']} was {seen} kWh, not {spec['kwh']}")
    if figures.highest_hour_kwh < float(expect.get("highest_hour_at_least", 0)) - 1e-6:
        failures.append(
            f"highest hour {figures.highest_hour_kwh:.3f} kWh, below "
            f"{expect['highest_hour_at_least']}: the budget was not used"
        )
    if "budget_reached" in expect:
        top = max((r.budget_kwh for r in recorder.rows), default=0.0)
        if top < float(expect["budget_reached"]) - 0.01:
            failures.append(f"budget never reached {expect['budget_reached']} kWh: top {top:.2f}")
    for name in expect.get("car_full", []):
        car = world.cars[slug(name)]
        if not car.full:
            failures.append(f"{name}: car stopped at {car.soc_pct:.1f} %, short of its target")
    return failures


def _item_id(command: TurnOffLoad | TurnOnLoad | SetThermostat) -> str:
    return command.thermostat_id if isinstance(command, SetThermostat) else command.load_id


def _is_shed(command: TurnOffLoad | TurnOnLoad | SetThermostat, world: _World) -> bool:
    if isinstance(command, TurnOffLoad):
        return True
    return isinstance(command, SetThermostat) and "turned down" in command.reason


def _check_shed_order(world: _World, recorder: Recorder) -> list[str]:
    """L3, T5: nothing earlier in shed order still on when a later one is shed, and nothing
    later in shed order still shed when an earlier one is restored."""
    order = {slug(x.name): x.shed_order for x in world.scenario.loads}
    order |= {slug(x.name): x.shed_order for x in world.scenario.thermostats}
    rows = {r.time: r for r in recorder.rows}
    failures = []
    for at, command in recorder.shed_sent:
        row, rank = rows[at], order[_item_id(command)]
        if _is_shed(command, world):
            still_on = [
                iid
                for iid, view in row.views.items()
                if order[iid] < rank
                and view == "normal"
                and (row.items[iid] == "on" or row.items[iid].endswith("heating"))
            ]
            if still_on:
                failures.append(f"{at}: {command.reason}, while {still_on} still on")
        elif "maximum" not in command.reason and "below" not in command.reason:
            still_shed = [
                iid for iid, view in row.views.items() if order[iid] > rank and view == "shed"
            ]
            if still_shed:
                failures.append(f"{at}: {command.reason}, while {still_shed} still shed")
    return failures


# A transition (hold, update interval, apply delay) may break an ordering rule for a while.
ORDER_ALLOWANCE = timedelta(minutes=3)


def _streak_failures(rows: list[tuple[datetime, bool]], what: str) -> list[str]:
    """Fail when a condition stays broken longer than the allowance."""
    since: datetime | None = None
    for at, broken in rows:
        if not broken:
            since = None
            continue
        since = since or at
        if at - since > ORDER_ALLOWANCE:
            return [f"{what} from {since} for more than {ORDER_ALLOWANCE}"]
    return []


def _cap_a(world: _World, cid: str) -> int:
    """The most a charger can draw: its maximum, its car's maximum and its circuit."""
    spec = next(c for c in world.scenario.chargers if slug(c.name) == cid)
    cap = min(spec.max_current_a, spec.hardware_max_a)
    if spec.car is not None:
        cap = min(cap, spec.car.max_current_a)
    if spec.circuit is not None:
        cap = min(cap, int(world.circuits[slug(spec.circuit)].rating_a))
    return cap


def _check_priority(world: _World, recorder: Recorder) -> list[str]:
    """C13, C14: the lower priority runs above its minimum only while the higher is full."""
    specs = sorted(world.scenario.chargers, key=lambda c: c.priority)
    high, low = slug(specs[0].name), slug(specs[-1].name)
    rows = []
    for r in recorder.rows:
        h, lo = r.chargers[high], r.chargers[low]
        both = h.status == "charging" and lo.status == "charging"
        rows.append(
            (
                r.time,
                both
                and lo.current_a > specs[-1].min_current_a
                and h.current_a < _cap_a(world, high),
            )
        )
    return _streak_failures(rows, f"{low} ran above its minimum while {high} was not full")


def _check_equal_split(world: _World, recorder: Recorder) -> list[str]:
    """C15: equal priorities stay within 1 A of each other unless one is at its cap."""
    a, b = (slug(c.name) for c in world.scenario.chargers[:2])
    rows = []
    for r in recorder.rows:
        ca, cb = r.chargers[a], r.chargers[b]
        both = ca.status == "charging" and cb.status == "charging"
        lo, hi = sorted(((ca.current_a, a), (cb.current_a, b)))
        uneven = hi[0] - lo[0] > 1 and lo[0] < _cap_a(world, lo[1])
        rows.append((r.time, both and uneven))
    return _streak_failures(rows, f"{a} and {b} were split unevenly")


def _check_current_at(world: _World, recorder: Recorder, check: dict[str, Any]) -> list[str]:
    """The current a charger draws at one moment is within the given bounds."""
    at = resolve_time(check["at"], world.scenario.start, world.scenario.tz)
    cid = slug(str(check["charger"]))
    row = next((r for r in recorder.rows if r.time >= at), None)
    if row is None:
        return [f"no row at {at}"]
    current = row.chargers[cid].current_a
    low, high = check.get("at_least"), check.get("at_most")
    if low is not None and current < int(low):
        return [f"{at}: {cid} draws {current} A, less than {low} A"]
    if high is not None and current > int(high):
        return [f"{at}: {cid} draws {current} A, more than {high} A"]
    return []


def _phase_changes(recorder: Recorder) -> list[tuple[datetime, str, int]]:
    """Every move of a circuit between 1 and 3 phases, from the circuit limits sent."""
    changes = []
    last: dict[str, int] = {}
    for at, command in recorder.circuit_sent:
        phases = 1 if min(command.currents_a[1:]) < 6 else 3
        if last.get(command.circuit_id, 3) != phases:
            changes.append((at, command.circuit_id, phases))
        last[command.circuit_id] = phases
    return changes


def _check_offline(world: _World) -> list[str]:
    """U6, U7: once the addon has stopped, every circuit ends on its offline limit."""
    failures = []
    for circuit in world.circuits.values():
        if not circuit.on_offline or circuit.offline_a is None:
            failures.append(f"circuit {circuit.id} is not on its offline limit at the end")
            continue
        for cid in circuit.chargers:
            if world.chargers[cid].current_a() > max(circuit.offline_a):
                failures.append(f"{cid} draws more than the offline limit at the end")
    return failures


def _check_resent(world: _World, recorder: Recorder) -> list[str]:
    """U9: after a charger restart, its circuit limit and charger limit go again soon."""
    failures = []
    allowance = timedelta(seconds=90)
    for spec in world.scenario.charger_restarts:
        cid = slug(spec.charger)
        back = spec.at + timedelta(seconds=spec.down_s)
        circuit = world.chargers[cid].circuit
        assert circuit is not None
        if not any(
            back <= at <= back + allowance
            and c.circuit_id.removeprefix("charger:") in (circuit.id.removeprefix("charger:"), cid)
            for at, c in recorder.circuit_sent
        ):
            failures.append(f"circuit limit not sent again within {allowance} of {cid} returning")
        if not any(
            back <= s.time <= back + allowance
            and isinstance(s.command, SetChargerLimit | PauseCharger)
            and s.command.charger_id == cid
            for s in recorder.sent
        ):
            failures.append(f"charger limit not sent again within {allowance} of {cid} returning")
    return failures


def _check_circuits(world: _World, recorder: Recorder) -> list[str]:
    """The limits handed to chargers on one circuit add up to no more than its rating."""
    failures = []
    for name, circuit in world.circuits.items():
        if name.startswith("charger:"):
            continue  # A charger alone on its circuit is held by its own maximum.
        rating, members = circuit.rating_a, circuit.chargers
        rows = []
        for r in recorder.rows:
            total = sum(
                r.chargers[m].limit_a or 0 for m in members if r.chargers[m].status == "charging"
            )
            rows.append((r.time, total > rating))
        failures += _streak_failures(rows, f"limits on circuit {name} above {rating} A")
    return failures


def _check_updates(world: _World, recorder: Recorder, spec: Any) -> list[str]:
    limit = int(spec["max"]) if isinstance(spec, dict) else int(spec)
    after = None
    if isinstance(spec, dict) and "after" in spec:
        after = resolve_time(spec["after"], world.scenario.start, world.scenario.tz)
    count = len(
        {(s.time, s.command.charger_id) for s in recorder.sent if after is None or s.time >= after}
    )
    if count > limit:
        return [f"{count} charger updates{f' after {after}' if after else ''}, at most {limit}"]
    return []


def _check_reduction(world: _World, recorder: Recorder, within_s: float) -> list[str]:
    failures = []
    for event in world.scenario.events:
        if event.house_load_w <= 0:
            continue
        first = next(
            (s for s in recorder.sent if s.reduction and event.start <= s.time < event.end), None
        )
        if first is None:
            failures.append(f"no reduction after the peak at {event.start}")
        elif (first.time - event.start).total_seconds() > within_s:
            failures.append(
                f"reduction came {(first.time - event.start).total_seconds():.0f} s after the "
                f"peak at {event.start}, more than {within_s:.0f} s"
            )
    return failures


def _check_restored(world: _World, recorder: Recorder) -> list[str]:
    events = world.scenario.events
    if not events:
        return ["restored_after_peak needs at least one event"]
    first_start = min(e.start for e in events)
    last_end = max(e.end for e in events)
    failures = []
    for cid in world.chargers:
        before = [r.chargers[cid].current_a for r in recorder.rows if r.time < first_start]
        after = [r.chargers[cid].current_a for r in recorder.rows if r.time >= last_end]
        if before and after and max(after) < before[-1]:
            failures.append(
                f"{cid} ran at {before[-1]} A before the peak but only reached "
                f"{max(after)} A after it"
            )
    return failures


def _check_tail(world: _World, recorder: Recorder, minutes: float) -> list[str]:
    window = world.config.budget.window
    tail = timedelta(minutes=minutes)
    return [
        f"{s.time}: increase in the last {minutes:.0f} minutes of the hour: {s.command.reason}"
        for s in recorder.sent
        if s.increase and time_left(s.time, window) <= tail
    ]
