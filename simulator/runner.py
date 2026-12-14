"""Runs one scenario: wires the simulated house to the control logic and checks the result."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import UTC, datetime, time, timedelta
from pathlib import Path
from typing import Any

from custom_components.headroom.core import (
    BudgetConfig,
    CarConfig,
    CarReading,
    ChargerConfig,
    CircuitConfig,
    ControlConfig,
    ControlState,
    LoadConfig,
    Notify,
    PauseCharger,
    PhaseMode,
    Readings,
    ResumeCharger,
    SetChargerLimit,
    SetChargerPhaseMode,
    SetCircuitLimit,
    SetCircuitOfflineLimit,
    SetThermostat,
    ThermostatConfig,
    TurnOffLoad,
    TurnOnLoad,
    set_charge_now,
    set_enabled,
    set_excluded,
    setup_commands,
    step,
)
from custom_components.headroom.core.budget import energy_kwh, time_left, window_start
from custom_components.headroom.core.charger import current_limit_a
from custom_components.headroom.easee import to_service_call

from .car import SimCar
from .circuit import SimCircuit
from .clock import SimClock
from .easee import ForbiddenActionError, SimEaseeCharger
from .house import HouseLoad, LoadEvent
from .loads import SimSwitch, SimThermostat
from .meter import SimMeter
from .month import TrueMonth
from .recorder import ChargerRow, Figures, Recorder, SentCommand, TickRow
from .replay import ReplayHouse
from .rules import REACTION_ALLOWANCE, RuleChecker, RuleViolationError
from .scenario import OverrideSpec, Scenario, resolve_time


@dataclass
class RunResult:
    scenario: Scenario
    figures: Figures
    recorder: Recorder
    failures: list[str] = field(default_factory=list)
    timeline: Path | None = None
    final_state: ControlState | None = None

    @property
    def ok(self) -> bool:
        return not self.failures


def slug(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", name.lower()).strip("_")


def build_config(scenario: Scenario) -> ControlConfig:
    """The controller configuration a scenario describes. Every car is linked to its charger."""
    cars = tuple(
        CarConfig(
            id=f"{slug(c.name)}_car",
            name=f"{c.name} car",
            capacity_kwh=c.car.capacity_kwh,
            assumed_soc_pct=c.car.assumed,
            target_pct=c.car.target,
            ready_by=(c.car.ready_by.astimezone(scenario.tz).time() if c.car.ready_by else time(7)),
            efficiency=c.car.efficiency,
            not_before=c.car.not_before,
        )
        for c in scenario.chargers
        if c.car is not None
    )
    return ControlConfig(
        budget=BudgetConfig(
            hour_budget_kwh=scenario.hour_budget_kwh,
            dynamic=scenario.dynamic,
            tariff_steps_kwh=scenario.tariff_steps,
            ceiling_kwh=scenario.ceiling_kwh,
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
                circuit_id=slug(c.circuit) if c.circuit else None,
                car_id=f"{slug(c.name)}_car" if c.car is not None else None,
                control_mode=c.control_mode,
            )
            for c in scenario.chargers
        ),
        circuits=tuple(CircuitConfig(slug(c.name), c.rated_current_a) for c in scenario.circuits),
        cars=cars,
        at_risk_first=scenario.at_risk_first,
        loads=tuple(
            LoadConfig(
                id=slug(x.name),
                name=x.name,
                rated_power_w=x.rated_w,
                shed_order=x.shed_order,
                min_off=timedelta(minutes=x.min_off_min),
                max_off=timedelta(minutes=x.max_off_min),
                min_on=timedelta(minutes=x.min_on_min),
            )
            for x in scenario.loads
        ),
        thermostats=tuple(
            ThermostatConfig(
                id=slug(x.name),
                name=x.name,
                rated_power_w=x.rated_w,
                shed_order=x.shed_order,
                turn_down_c=x.turn_down,
                setback_c=x.setback,
                lowest_room_c=x.lowest_room,
                max_down=timedelta(minutes=x.max_down_min),
                min_normal=timedelta(minutes=x.min_normal_min),
            )
            for x in scenario.thermostats
        ),
        shed_after_pause=scenario.shed_after_pause,
        safety_net=scenario.safety_net,
        circuit_ttl=timedelta(minutes=scenario.circuit_ttl_min),
        offline_limit_a=scenario.offline_limit_a,
    )


@dataclass
class _World:
    """Everything simulated in one run."""

    scenario: Scenario
    config: ControlConfig
    clock: SimClock
    house: HouseLoad | ReplayHouse
    meter: SimMeter
    chargers: dict[str, SimEaseeCharger]
    cars: dict[str, SimCar]
    circuits: dict[str, SimCircuit]
    switches: dict[str, SimSwitch] = field(default_factory=dict)
    rooms: dict[str, SimThermostat] = field(default_factory=dict)
    final_state: ControlState | None = None  # The controller's state after the last step.


def _apply_override(config: ControlConfig, state: ControlState, spec: OverrideSpec) -> ControlState:
    if spec.kind == "master":
        return set_enabled(config, state, spec.on)
    assert spec.charger is not None
    if spec.kind == "charge_now":
        return set_charge_now(config, state, slug(spec.charger), spec.on)
    return set_excluded(config, state, slug(spec.charger), spec.on)


def _circuits(scenario: Scenario, chargers: dict[str, SimEaseeCharger]) -> dict[str, SimCircuit]:
    """Every charger is on a circuit: a configured one, or one of its own."""
    found = {
        slug(c.name): SimCircuit(
            slug(c.name),
            c.rated_current_a,
            [slug(ch.name) for ch in scenario.chargers if ch.circuit == c.name],
            ttl_minute=scenario.window / 60,
        )
        for c in scenario.circuits
    }
    for spec in scenario.chargers:
        cid = slug(spec.name)
        if spec.circuit is None:
            found[f"charger:{cid}"] = SimCircuit(
                f"charger:{cid}", float(spec.hardware_max_a), [cid], ttl_minute=scenario.window / 60
            )
    for circuit in found.values():
        for cid in circuit.chargers:
            chargers[cid].circuit = circuit
    return found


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
            reports_current=spec.reports_current,
            phase_switch=timedelta(seconds=spec.phase_switch_s),
            service_windows=spec.service_windows,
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
                unplug_at=car.unplug,
                ready_by=car.ready_by,
                reports_soc=car.reports_soc,
            )
    return _World(
        scenario=scenario,
        config=config,
        clock=SimClock(scenario.start, scenario.end, scenario.tick, scenario.tz),
        house=(
            ReplayHouse.from_spec(scenario.replay)
            if scenario.replay is not None
            else HouseLoad(
                scenario.house_base_w,
                [LoadEvent(e.start, e.end, e.house_load_w) for e in scenario.events],
            )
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
        circuits=_circuits(scenario, chargers),
        switches={
            slug(x.name): SimSwitch(
                id=slug(x.name),
                rated_w=x.rated_w,
                has_power_entity=x.power_entity,
                cycle_on=timedelta(minutes=x.cycle_on_min) if x.cycle_on_min else None,
                cycle_off=timedelta(minutes=x.cycle_off_min) if x.cycle_off_min else None,
                unavailable=list(x.unavailable),
                by_hand=list(x.by_hand),
                start=scenario.start,
            )
            for x in scenario.loads
        },
        rooms={
            slug(x.name): SimThermostat(
                id=slug(x.name),
                rated_w=x.rated_w,
                target_c=x.target,
                room_c=x.room,
                outdoor_c=x.outdoor,
                has_power_entity=x.power_entity,
                unavailable=list(x.unavailable),
                target_by_hand=list(x.target_by_hand),
                mode_by_hand=list(x.mode_by_hand),
            )
            for x in scenario.thermostats
        },
    )


def _share_circuits(world: _World) -> None:
    """Chargers on one circuit draw at most its rating together; Easee shares it out.

    How Easee splits a full circuit is not yet probed; this shares it in proportion to
    what each car would draw.
    """
    for circuit in world.circuits.values():
        chargers = [world.chargers[cid] for cid in circuit.chargers]
        p1, p2, p3 = circuit.limits()
        on_three = any(c.phases_in_use == 3 and c.desired_a() for c in chargers)
        available = min(p1, p2, p3) if on_three else p1
        for charger in chargers:
            charger.circuit_cap_a = None
        wanted = sum(c.desired_a() for c in chargers)
        if wanted > available:
            for charger in chargers:
                charger.circuit_cap_a = int(charger.desired_a() * available / wanted)


def _simulate(world: _World, recorder: Recorder) -> None:
    config, tick = world.config, world.scenario.tick
    checker = RuleChecker(config, tick)
    scenario = world.scenario
    state = ControlState()
    month = TrueMonth(
        scenario.tz,
        scenario.hour_budget_kwh,
        scenario.dynamic,
        scenario.tariff_steps,
        scenario.ceiling_kwh,
        dict(scenario.month_history),
    )
    if scenario.month_history and scenario.addon_saw_month:
        start_local = scenario.start.astimezone(scenario.tz)
        state = ControlState(  # As if the addon had run all month (B7, N3).
            day_peaks=tuple(sorted(scenario.month_history)),
            month_key=start_local.strftime("%Y-%m"),
            month_complete=True,
            last_step_at=scenario.start.astimezone(UTC) - tick,
        )
    window: datetime | None = None
    window_kwh = 0.0
    result = None
    lapsed: set[str] = set()  # Circuits whose safety net ran out during a restart.
    for setup in setup_commands(config):  # C7, U7: sent once, at setup.
        charger = world.chargers[setup.charger_id]
        charger.call_service(to_service_call(setup, setup.charger_id), scenario.start)

    for now in world.clock.ticks():
        local = world.clock.local(now)
        for cid, car in world.cars.items():
            charger = world.chargers[cid]
            gone = car.unplug_at is not None and car.unplug_at <= now
            if charger.car is None and car.plug_in_at is not None and car.plug_in_at <= now:
                if not gone:
                    charger.plug_in(car)
            elif charger.car is car and gone:
                charger.unplug()
        for spec in scenario.charger_restarts:
            if spec.at <= now < spec.at + tick:
                world.chargers[slug(spec.charger)].restart(now, timedelta(seconds=spec.down_s))
        for charger in world.chargers.values():
            charger.apply_due(now)
        addon_gone = scenario.addon_stops_at is not None and now >= scenario.addon_stops_at
        # During a Home Assistant restart nothing renews the safety net. If its time to live
        # is shorter than the restart, it falls to the offline limit, which is its purpose.
        restarting = (
            scenario.restart_at is not None
            and scenario.restart_at
            <= now
            <= scenario.restart_at + timedelta(seconds=scenario.restart_gap_s) + tick
        )
        for circuit in world.circuits.values():
            circuit.update(now)
            if circuit.expired_at == now and restarting and config.safety_net:
                lapsed.add(circuit.id)
            if circuit.expired_at == now and not addon_gone and not restarting:
                raise RuleViolationError(  # U6: renewed before it runs out.
                    f"{now}: circuit limit of {circuit.id} ran out while the addon was running"
                )
        for charger in world.chargers.values():
            charger.update(now)
        if lapsed and not restarting and not addon_gone:
            raise RuleViolationError(  # U6: back from a restart, the safety net goes at once.
                f"{now}: safety net of {sorted(lapsed)} not sent again after the restart"
            )
        _share_circuits(world)

        this_window = window_start(local, config.budget.window)
        if this_window != window:
            if window is not None:
                recorder.window_totals[window] = window_kwh
                if not addon_gone:  # Nothing is in control once the addon has stopped.
                    checker.window_ended(window, window_kwh)
                month.add_window(window, window_kwh)
                key = window.astimezone(scenario.tz).strftime("%Y-%m")
                recorder.month_averages[key] = month.average(window)
            window, window_kwh = this_window, 0.0
            checker.budget_kwh = month.budget(local)
            recorder.window_budgets[window] = checker.budget_kwh
            if scenario.meter.month_values:  # The reader's month values, after each hour.
                world.meter.month_threshold_kwh = month.threshold(local)
                world.meter.month_peaks_kwh = tuple(month.peaks(local))

        for switch in world.switches.values():
            switch.person(now, tick)
        for room in world.rooms.values():
            room.person(now, tick)
            room.update_heating()

        house_w = world.house.power_w(now)
        house_w += sum(sw.power_w(now) for sw in world.switches.values())
        house_w += sum(room.power_w() for room in world.rooms.values())
        charger_w = {cid: c.power_w() for cid, c in world.chargers.items()}
        import_w = house_w + sum(charger_w.values())
        world.meter.observe(now, import_w)

        charger_readings = {cid: c.reading() for cid, c in world.chargers.items()}
        car_readings = {
            f"{cid}_car": CarReading(soc_pct=car.soc_pct, soc_updated_at=now)
            for cid, car in world.cars.items()
            if car.reports_soc
        }
        for change in scenario.overrides:  # C18, K8: the user changes a setting.
            if change.at <= now < change.at + tick:
                state = _apply_override(config, state, change)
        for foreign in scenario.foreign_limits:  # O10: another service sets the limit.
            if foreign.at <= now < foreign.at + tick:
                world.chargers[slug(foreign.charger)].dynamic_limit_a = foreign.limit_a
        if not state.enabled:
            checker.uncontrolled = True  # K8: nothing is held to the budget this hour.
        restart = scenario.restart_at
        if restart is not None and restart <= now < restart + tick:
            state = ControlState.from_dict(json.loads(json.dumps(state.to_dict())))  # N3
        stopped = (
            restart is not None
            and restart <= now < restart + timedelta(seconds=scenario.restart_gap_s)
            and result is not None
        ) or (addon_gone and result is not None)
        if not stopped:
            result = step(
                config,
                state,
                Readings(
                    local,
                    world.meter.read(),
                    charger_readings,
                    car_readings,
                    {lid: sw.reading(now) for lid, sw in world.switches.items()},
                    {tid: room.reading(now) for tid, room in world.rooms.items()},
                ),
            )
            state = result.state
            world.final_state = state
        assert result is not None
        commands = () if stopped else result.commands

        checker.check_commands(now, commands, charger_readings)
        touched = set()
        for command in commands:
            if isinstance(command, Notify):
                recorder.notifications.append((local, command.reason))
                continue
            if isinstance(command, SetCircuitLimit | SetCircuitOfflineLimit | SetChargerPhaseMode):
                world.chargers[command.charger_id].call_service(
                    to_service_call(command, command.charger_id), now
                )
                if isinstance(command, SetCircuitLimit):
                    recorder.circuit_sent.append((local, command))
                    lapsed.discard(command.circuit_id)
                continue
            if not isinstance(command, SetChargerLimit | PauseCharger | ResumeCharger):
                _apply_shedding(world, command, now)
                recorder.shed_sent.append((local, command))
                continue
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
        if not addon_gone:
            checker.check_shed(now, world.switches, world.rooms, stopped=stopped)
        sheddable_on = any(
            result.status.loads.get(lid) is not None
            and result.status.loads[lid].state == "normal"
            and sw.power_w(now) > 0
            for lid, sw in world.switches.items()
        ) or any(
            result.status.thermostats.get(tid) is not None
            and result.status.thermostats[tid].state == "normal"
            and room.heating
            for tid, room in world.rooms.items()
        )
        checker.check_tick(
            now,
            true_projected_kwh=window_kwh + energy_kwh(import_w, left),
            charger_currents={  # C18: an excluded charger is not the addon's to reduce.
                cid: c.current_a()
                for cid, c in world.chargers.items()
                if not state.charger(cid).excluded
            },
            sheddable_on=sheddable_on,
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
                        phases=c.phases_in_use,
                        deadline=(
                            result.status.cars[f"{cid}_car"].deadline.value
                            if f"{cid}_car" in result.status.cars
                            else None
                        ),
                    )
                    for cid, c in world.chargers.items()
                },
                commands=tuple(c.reason for c in commands),
                budget_kwh=result.status.budget_kwh,
                views={
                    **{k: v.state for k, v in result.status.loads.items()},
                    **{k: v.state for k, v in result.status.thermostats.items()},
                },
                items={
                    **{
                        lid: "unavailable"
                        if sw.reading(now).is_on is None
                        else ("on" if sw.is_on else f"off ({sw.off_by})")
                        for lid, sw in world.switches.items()
                    },
                    **{
                        tid: f"{room.target_c:.1f}/{room.room_c:.1f}"
                        f"{' heating' if room.heating else ''}"
                        for tid, room in world.rooms.items()
                    },
                },
            )
        )

        # Physics over the coming tick: power holds until the next tick.
        world.meter.accumulate(now, tick, import_w)
        window_kwh += energy_kwh(import_w, tick)
        for room in world.rooms.values():
            room.advance(tick)
        for lid, sw in world.switches.items():
            if not sw.is_on:
                recorder.minutes_off[lid] = recorder.minutes_off.get(lid, 0.0) + tick / timedelta(
                    minutes=1
                )
        for cid, charger in world.chargers.items():
            if charger.car is not None:
                kwh = energy_kwh(charger_w[cid], tick)
                charger.car.add_energy(kwh, now + tick)
                charger.session_energy_kwh += kwh
                recorder.energy_to_car_kwh[cid] = recorder.energy_to_car_kwh.get(cid, 0.0) + kwh

    if window is not None:
        recorder.window_totals[window] = window_kwh
        if world.scenario.end >= window + config.budget.window:
            if scenario.addon_stops_at is None:
                checker.window_ended(window, window_kwh)
            month.add_window(window, window_kwh)
            key = window.astimezone(scenario.tz).strftime("%Y-%m")
            recorder.month_averages[key] = month.average(window)


def _apply_shedding(
    world: _World, command: TurnOffLoad | TurnOnLoad | SetThermostat, now: datetime
) -> None:
    """Carry out a load or thermostat command, checking the rules that apply to it."""
    if isinstance(command, TurnOffLoad):
        world.switches[command.load_id].turn(False, now)
    elif isinstance(command, TurnOnLoad):
        switch = world.switches[command.load_id]
        if switch.off_by != "addon":  # L6
            raise RuleViolationError(
                f"{now}: {command.load_id} turned on, but the addon did not turn it off"
            )
        switch.turn(True, now)
    else:
        room = world.rooms[command.thermostat_id]
        if room.hvac_mode != "heat":
            raise RuleViolationError(f"{now}: {command.thermostat_id} set while not heating")
        down = command.target_c < room.target_c
        room.set_target(command.target_c, now, by_addon_down=down)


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
    result = RunResult(scenario, figures, recorder, failures, final_state=world.final_state)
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
