"""Runs one scenario: wires the simulated house to the control logic and checks the result."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import UTC, datetime, time, timedelta
from pathlib import Path

from custom_components.headroom.chargers import ChargerActions
from custom_components.headroom.chargers.easee_actions import EaseeActions
from custom_components.headroom.chargers.generic_actions import GenericActions, generic_traits
from custom_components.headroom.core import (
    BudgetConfig,
    CarConfig,
    CarReading,
    ChargerConfig,
    ChargerTraits,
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

from .car import SimCar
from .circuit import SimCircuit
from .clock import SimClock
from .easee import ForbiddenActionError, SimEaseeCharger
from .expectations import check_expectations
from .generic import SimNumberCharger
from .house import HouseLoad, LoadEvent
from .loads import SimSwitch, SimThermostat
from .meter import SimMeter
from .month import TrueMonth
from .recorder import ChargerRow, Figures, Recorder, SentCommand, TickRow
from .replay import ReplayHouse
from .rules import RuleChecker, RuleViolationError
from .scenario import ChargerSpec, OverrideSpec, Scenario, slug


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


def _generic_data(spec: ChargerSpec) -> dict[str, object]:
    """A generic charger's subentry data, as the setup flow saves it (G2, G4)."""
    cid = slug(spec.name)
    return {
        "limit_entity": f"number.{cid}_limit",
        "charge_switch_entity": f"switch.{cid}_charging" if spec.charge_switch else None,
        "zero_stops": spec.number_min_a <= 0,
    }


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
                traits=generic_traits(_generic_data(c))
                if c.charger_type == "generic"
                else ChargerTraits(),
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
    actions: dict[str, ChargerActions]  # G1: each charger's type turns commands into calls.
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
        if spec.circuit is None and spec.charger_type == "easee":  # G5: generic has none.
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
    actions: dict[str, ChargerActions] = {}
    for spec in scenario.chargers:
        cid = slug(spec.name)
        generic = spec.charger_type == "generic"
        charger = (SimNumberCharger if generic else SimEaseeCharger)(
            id=cid,
            phases=1 if spec.phase_mode is PhaseMode.ONE else 3,
            voltage=spec.voltage,
            hardware_max_a=spec.hardware_max_a,
            apply_delay=timedelta(seconds=spec.apply_delay_s),
            reports_current=spec.reports_current,
            phase_switch=timedelta(seconds=spec.phase_switch_s),
            service_windows=spec.service_windows,
        )
        if isinstance(charger, SimNumberCharger):
            charger.number_min_a = spec.number_min_a
            charger.has_switch = spec.charge_switch
            charger.reports_status = spec.reports_status
            actions[cid] = GenericActions.from_data(_generic_data(spec))
        else:
            actions[cid] = EaseeActions(cid)  # The simulated charger's serial is its id.
        chargers[cid] = charger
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
        actions=actions,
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
        charger.call_service(world.actions[setup.charger_id].call(setup), scenario.start)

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
                    world.actions[command.charger_id].call(command), now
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
                world.actions[command.charger_id].call(command), now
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
