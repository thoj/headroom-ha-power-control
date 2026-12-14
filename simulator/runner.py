"""Runs one scenario: wires the simulated house to the control logic and checks the result."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from custom_components.headroom.core import (
    BudgetConfig,
    ChargerConfig,
    ControlConfig,
    ControlState,
    PauseCharger,
    PhaseMode,
    Readings,
    ResumeCharger,
    SetChargerLimit,
    step,
)
from custom_components.headroom.core.budget import energy_kwh, time_left, window_start
from custom_components.headroom.core.charger import current_limit_a
from custom_components.headroom.easee import to_service_call

from .car import SimCar
from .clock import SimClock
from .easee import ForbiddenActionError, SimEaseeCharger
from .house import HouseLoad, LoadEvent
from .meter import SimMeter
from .recorder import ChargerRow, Figures, Recorder, SentCommand, TickRow
from .rules import RuleChecker, RuleViolationError
from .scenario import Scenario, resolve_time


@dataclass
class RunResult:
    scenario: Scenario
    figures: Figures
    recorder: Recorder
    failures: list[str] = field(default_factory=list)
    timeline: Path | None = None

    @property
    def ok(self) -> bool:
        return not self.failures


def slug(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", name.lower()).strip("_")


def build_config(scenario: Scenario) -> ControlConfig:
    """The controller configuration a scenario describes."""
    return ControlConfig(
        budget=BudgetConfig(
            hour_budget_kwh=scenario.hour_budget_kwh,
            safety_margin_kwh=scenario.safety_margin_kwh,
            window=scenario.window,
        ),
        chargers=tuple(
            ChargerConfig(
                id=slug(c.name),
                name=c.name,
                phase_mode=c.phase_mode,
                voltage=c.voltage,
                min_current_a=c.min_current_a,
                max_current_a=c.max_current_a,
                priority=c.priority,
            )
            for c in scenario.chargers
        ),
    )


@dataclass
class _World:
    """Everything simulated in one run."""

    scenario: Scenario
    config: ControlConfig
    clock: SimClock
    house: HouseLoad
    meter: SimMeter
    chargers: dict[str, SimEaseeCharger]
    cars: dict[str, SimCar]


def _build_world(scenario: Scenario) -> _World:
    config = build_config(scenario)
    chargers: dict[str, SimEaseeCharger] = {}
    cars: dict[str, SimCar] = {}
    for spec in scenario.chargers:
        cid = slug(spec.name)
        chargers[cid] = SimEaseeCharger(
            id=cid,
            phases=1 if spec.phase_mode is PhaseMode.ONE else 3,
            voltage=spec.voltage,
            hardware_max_a=spec.hardware_max_a,
            apply_delay=timedelta(seconds=spec.apply_delay_s),
        )
        if spec.car is not None:
            car = spec.car
            cars[cid] = SimCar(
                capacity_kwh=car.capacity_kwh,
                soc_pct=car.charge,
                target_pct=car.target,
                max_current_a=car.max_current_a,
                phases=car.phases,
                efficiency=car.efficiency,
                plug_in_at=car.plug_in or scenario.start,
                ready_by=car.ready_by,
            )
    return _World(
        scenario=scenario,
        config=config,
        clock=SimClock(scenario.start, scenario.end, scenario.tick, scenario.tz),
        house=HouseLoad(
            scenario.house_base_w,
            [LoadEvent(e.start, e.end, e.house_load_w) for e in scenario.events],
        ),
        meter=SimMeter(
            tz=scenario.tz,
            window=scenario.window,
            interval=timedelta(seconds=scenario.meter.interval_s),
            has_hour_import=scenario.meter.hour_import,
            clock_offset=timedelta(seconds=scenario.meter.clock_offset_s),
            silent_from=scenario.meter.silent_from,
        ),
        chargers=chargers,
        cars=cars,
    )


def _simulate(world: _World, recorder: Recorder) -> None:
    config, tick = world.config, world.scenario.tick
    checker = RuleChecker(config, tick)
    state = ControlState()
    window: datetime | None = None
    window_kwh = 0.0

    for now in world.clock.ticks():
        local = world.clock.local(now)
        for cid, car in world.cars.items():
            charger = world.chargers[cid]
            if charger.car is None and car.plug_in_at is not None and car.plug_in_at <= now:
                charger.plug_in(car)
        for charger in world.chargers.values():
            charger.apply_due(now)

        this_window = window_start(local, config.budget.window)
        if this_window != window:
            if window is not None:
                recorder.window_totals[window] = window_kwh
                checker.window_ended(window, window_kwh)
            window, window_kwh = this_window, 0.0

        house_w = world.house.power_w(now)
        charger_w = {cid: c.power_w() for cid, c in world.chargers.items()}
        import_w = house_w + sum(charger_w.values())
        world.meter.observe(now, import_w)

        charger_readings = {cid: c.reading() for cid, c in world.chargers.items()}
        result = step(config, state, Readings(local, world.meter.read(), charger_readings))
        state = result.state

        checker.check_commands(now, result.commands, charger_readings)
        touched = set()
        for command in result.commands:
            reported = charger_readings[command.charger_id].reported_limit_a
            held = current_limit_a(reported)
            recorder.sent.append(
                SentCommand(
                    time=local,
                    command=command,
                    reduction=isinstance(command, PauseCharger)
                    or (isinstance(command, SetChargerLimit) and command.current_a < held),
                    increase=isinstance(command, ResumeCharger)
                    or (isinstance(command, SetChargerLimit) and command.current_a > held),
                )
            )
            world.chargers[command.charger_id].call_service(
                to_service_call(command, command.charger_id), now
            )
            touched.add(command.charger_id)
        for cid in touched:
            recorder.updates_per_charger[cid] = recorder.updates_per_charger.get(cid, 0) + 1

        left = time_left(local, config.budget.window)
        checker.check_tick(
            now,
            true_projected_kwh=window_kwh + energy_kwh(import_w, left),
            charger_currents={cid: c.current_a() for cid, c in world.chargers.items()},
        )
        recorder.rows.append(
            TickRow(
                time=local,
                house_w=house_w,
                import_w=import_w,
                window_kwh=window_kwh,
                projected_kwh=result.status.projected_kwh,
                headroom_kwh=result.status.headroom_kwh,
                safe_mode=result.status.safe_mode,
                chargers={
                    cid: ChargerRow(
                        status=c.status().value,
                        limit_a=c.dynamic_limit_a,
                        current_a=c.current_a(),
                        power_w=charger_w[cid],
                        soc_pct=c.car.soc_pct if c.car else None,
                    )
                    for cid, c in world.chargers.items()
                },
                commands=tuple(c.reason for c in result.commands),
            )
        )

        # Physics over the coming tick: power holds until the next tick.
        world.meter.accumulate(now, tick, import_w)
        window_kwh += energy_kwh(import_w, tick)
        for cid, charger in world.chargers.items():
            if charger.car is not None:
                kwh = energy_kwh(charger_w[cid], tick)
                charger.car.add_energy(kwh, now + tick)
                recorder.energy_to_car_kwh[cid] = recorder.energy_to_car_kwh.get(cid, 0.0) + kwh

    if window is not None:
        recorder.window_totals[window] = window_kwh
        if world.scenario.end >= window + config.budget.window:
            checker.window_ended(window, window_kwh)


def _deadlines(world: _World) -> dict[str, bool]:
    met = {}
    for cid, car in world.cars.items():
        if car.ready_by is not None:
            met[cid] = car.reached_target_at is not None and car.reached_target_at <= car.ready_by
    return met


def run_scenario(scenario: Scenario, output_dir: Path | None = None) -> RunResult:
    """Run a scenario, check its rules on every tick and its expectations at the end."""
    world = _build_world(scenario)
    recorder = Recorder()
    failures: list[str] = []
    try:
        _simulate(world, recorder)
    except (RuleViolationError, ForbiddenActionError) as error:
        failures.append(f"rule broken: {error}")
    figures = recorder.figures(scenario.hour_budget_kwh, _deadlines(world))
    if not failures:
        failures += check_expectations(world, recorder, figures)
    result = RunResult(scenario, figures, recorder, failures)
    if failures and output_dir is not None:
        result.timeline = output_dir / f"{slug(scenario.name)}.csv"
        recorder.write_csv(result.timeline)
    return result


# ---------------------------------------------------------------- expectations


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
    if "max_pauses" in expect:
        pauses = [s for s in recorder.sent if isinstance(s.command, PauseCharger)]
        if len(pauses) > int(expect["max_pauses"]):
            failures += [f"{s.time}: unexpected pause: {s.command.reason}" for s in pauses]
    if "no_increase_in_last_minutes" in expect:
        failures += _check_tail(world, recorder, float(expect["no_increase_in_last_minutes"]))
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
