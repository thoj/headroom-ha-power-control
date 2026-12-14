"""Random runs: a seed gives one random evening and night (docs/Simulation.md).

Run ``python -m simulator.random_runs --seeds 1000`` to check the always-checked rules over
many seeds. A seed that fails should become a named scenario.
"""

from __future__ import annotations

import argparse
import random
import sys
import time
from dataclasses import replace
from datetime import date, datetime, timedelta
from datetime import time as clock_time
from pathlib import Path
from zoneinfo import ZoneInfo

from custom_components.headroom.core.model import ControlMode, PhaseMode

from .runner import RunResult, run_scenario
from .scenario import (
    DEFAULT_TIMEZONE,
    CarSpec,
    ChargerSpec,
    CircuitSpec,
    EventSpec,
    ForeignLimitSpec,
    LoadSpec,
    MeterSpec,
    OverrideSpec,
    RestartSpec,
    Scenario,
    ThermostatSpec,
)


def generate(seed: int) -> Scenario:
    """A random 16-hour run from 16:00, with random house load, plug-in and charge level."""
    rng = random.Random(seed)
    tz = ZoneInfo(DEFAULT_TIMEZONE)
    day = date(2026, 1, 1) + timedelta(days=rng.randrange(365))
    if rng.random() < 0.15:  # The last day of its month, so the run crosses into the next.
        day = (day.replace(day=28) + timedelta(days=4)).replace(day=1) - timedelta(days=1)
    start = datetime(day.year, day.month, day.day, 16, 0, tzinfo=tz)
    end = start + timedelta(hours=16)

    events = []
    for _ in range(rng.randint(2, 8)):
        at = start + timedelta(minutes=rng.randrange(16 * 60))
        events.append(
            EventSpec(
                start=at,
                end=at + timedelta(minutes=rng.randint(5, 60)),
                house_load_w=rng.uniform(1000, 7000),
            )
        )

    count = rng.choice([1, 1, 2, 2, 3])
    # Two or more chargers often share one circuit, as on the probe home.
    circuits = (
        (CircuitSpec("shared", rng.choice([16.0, 20.0, 25.0])),)
        if count > 1 and (rng.random() < 0.5)
        else ()
    )
    chargers = []
    for index in range(count):
        phase_mode = rng.choice([PhaseMode.ONE, PhaseMode.THREE])
        min_a = rng.choice([6, 6, 6, 8])
        chargers.append(
            ChargerSpec(
                name=f"charger {index + 1}",
                phase_mode=phase_mode,
                voltage=rng.choice([230, 400]),
                min_current_a=min_a,
                max_current_a=max(min_a, rng.choice([10, 16, 25, 32])),
                priority=rng.choice([index + 1, 1]),
                hardware_max_a=32,
                apply_delay_s=rng.uniform(1, 8),
                car=CarSpec(
                    capacity_kwh=rng.uniform(40, 100),
                    charge=rng.uniform(10, 70),
                    target=rng.uniform(80, 100),
                    plug_in=start + timedelta(minutes=rng.randrange(7 * 60)),
                    max_current_a=rng.choice([10, 16, 32]),
                    phases=rng.choice([1, 3, 3]),
                    ready_by=start + timedelta(hours=rng.uniform(12, 16)),
                    reports_soc=rng.random() < 0.6,
                    assumed=rng.uniform(20, 60),
                    not_before=clock_time(rng.choice([20, 21, 22, 23]), 0)
                    if rng.random() < 0.2
                    else None,
                ),
                circuit="shared" if circuits else None,
            )
        )

    def window() -> tuple[tuple[datetime, datetime], ...]:
        if rng.random() > 0.15:
            return ()
        at = start + timedelta(minutes=rng.randrange(15 * 60))
        return ((at, at + timedelta(minutes=rng.randint(1, 30))),)

    def by_hand() -> datetime:
        return start + timedelta(minutes=rng.randrange(16 * 60))

    count_loads = rng.choice([0, 0, 1, 2, 3])
    loads = tuple(
        LoadSpec(
            name=f"load {i + 1}",
            rated_w=rng.choice([500.0, 1000.0, 2000.0, 3000.0]),
            shed_order=rng.randint(1, 4),
            power_entity=rng.random() < 0.6,
            cycle_on_min=rng.choice([None, 20.0, 40.0]),
            cycle_off_min=rng.choice([10.0, 30.0]),
            min_off_min=rng.choice([0, 5, 10]),
            max_off_min=rng.choice([30, 60, 90]),
            min_on_min=rng.choice([5, 15]),
            unavailable=window(),
            by_hand=((by_hand(), rng.random() < 0.5),) if rng.random() < 0.2 else (),
        )
        for i in range(count_loads)
    )
    thermostats = tuple(
        ThermostatSpec(
            name=f"room {i + 1}",
            rated_w=rng.choice([800.0, 1500.0, 2500.0]),
            shed_order=rng.randint(1, 4),
            target=(target := rng.choice([19.0, 21.0, 22.0])),
            room=target - rng.uniform(0, 0.5),
            outdoor=rng.uniform(-20, 5),
            turn_down=rng.choice([2.0, 3.0, 5.0]),
            setback=rng.choice([None, None, 16.0]),
            lowest_room=target - rng.choice([1.0, 2.0, 4.0]),
            max_down_min=rng.choice([30, 60, 90]),
            power_entity=rng.random() < 0.4,
            unavailable=window(),
            target_by_hand=((by_hand(), target + 1),) if rng.random() < 0.15 else (),
            mode_by_hand=((by_hand(), "off"),) if rng.random() < 0.05 else (),
        )
        for i in range(rng.choice([0, 0, 1, 2]))
    )

    # Part 4: switchable chargers (all of them, as a circuit switches as one), chargers that
    # report their current, restarts, and the safety net with different times to live.
    switchable = rng.random() < 0.25
    chargers = [
        replace(
            c,
            phase_mode=PhaseMode.SWITCHABLE if switchable else c.phase_mode,
            reports_current=rng.random() < 0.6,
            phase_switch_s=rng.uniform(10, 90),
        )
        for c in chargers
    ]
    restarts = tuple(
        RestartSpec(
            rng.choice(chargers).name,
            start + timedelta(minutes=rng.randrange(15 * 60)),
            rng.uniform(20, 180),
        )
        for _ in range(1 if rng.random() < 0.15 else 0)
    )
    safety_net = rng.random() < 0.85
    ttl = rng.choice([5, 15, 30])

    # Part 5: limits-only chargers that another service starts and stops, charge now,
    # excluded chargers, the master switch, and another service changing a limit.
    def service_windows() -> tuple[tuple[datetime, datetime], ...]:
        out: list[tuple[datetime, datetime]] = []
        at = start
        for _ in range(rng.randint(1, 3)):
            at += timedelta(minutes=rng.randrange(10, 300))
            end = at + timedelta(minutes=rng.randrange(20, 240))
            out.append((at, end))
            at = end
        return tuple(out)

    def some_time() -> datetime:
        return start + timedelta(minutes=rng.randrange(15 * 60))

    chargers = [
        replace(c, control_mode=ControlMode.LIMITS_ONLY, service_windows=service_windows())
        if rng.random() < 0.25
        else c
        for c in chargers
    ]
    overrides: list[OverrideSpec] = []
    for c in chargers:
        if c.control_mode is ControlMode.FULL and rng.random() < 0.2:
            overrides.append(OverrideSpec(some_time(), "charge_now", True, c.name))
        if rng.random() < 0.1:
            at = some_time()
            overrides.append(OverrideSpec(at, "excluded", True, c.name))
            if rng.random() < 0.7:
                back = at + timedelta(minutes=rng.randrange(5, 180))
                overrides.append(OverrideSpec(back, "excluded", False, c.name))
    if rng.random() < 0.1:
        at = some_time()
        overrides.append(OverrideSpec(at, "master", False))
        if rng.random() < 0.7:
            overrides.append(
                OverrideSpec(at + timedelta(minutes=rng.randrange(5, 120)), "master", True)
            )
    foreign = tuple(
        ForeignLimitSpec(rng.choice(chargers).name, some_time(), rng.choice([6, 10, 16, 32]))
        for _ in range(rng.choice([0, 0, 0, 1, 4]))
    )

    dynamic = rng.random() < 0.35
    history = tuple(
        (date(day.year, day.month, d).isoformat(), round(rng.uniform(2, 14), 2))
        for d in sorted(rng.sample(range(1, day.day), min(day.day - 1, rng.randint(0, 4))))
    )
    budget = rng.choice([4.0, 5.0, 6.0, 8.0, 10.0])

    return Scenario(
        name=f"random seed {seed}",
        start=start,
        end=end,
        tz=tz,
        hour_budget_kwh=budget,
        dynamic=dynamic,
        ceiling_kwh=budget + rng.choice([2.0, 5.0]) if rng.random() < 0.2 else None,
        month_history=history if dynamic else (),
        addon_saw_month=rng.random() < 0.7,
        house_base_w=rng.uniform(300, 2500),
        meter=MeterSpec(
            interval_s=rng.choice([2.0, 5.0, 10.0]),
            hour_import=rng.random() < 0.5,
            # The real reader resets about 42 s late; cover up to 90 s late.
            clock_offset_s=rng.uniform(-90, 5),
            month_values=dynamic and rng.random() < 0.4,
        ),
        chargers=tuple(chargers),
        circuits=circuits,
        at_risk_first=rng.random() < 0.8,
        loads=loads,
        thermostats=thermostats,
        shed_after_pause=rng.random() < 0.2,
        restart_at=start + timedelta(minutes=rng.randrange(16 * 60))
        if rng.random() < 0.2
        else None,
        restart_gap_s=rng.choice([0.0, 30.0, 120.0]),
        safety_net=safety_net,
        circuit_ttl_min=ttl,
        charger_restarts=restarts,
        overrides=tuple(sorted(overrides, key=lambda o: o.at)),
        foreign_limits=foreign,
        events=tuple(events),
    )


def run_seed(seed: int, output_dir: Path | None = None) -> RunResult:
    return run_scenario(generate(seed), output_dir)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--seeds", type=int, default=100, help="number of seeds to run")
    parser.add_argument("--first", type=int, default=0, help="first seed")
    parser.add_argument("--output", type=Path, default=Path("sim-output"))
    args = parser.parse_args(argv)

    began = time.monotonic()
    failed = []
    for seed in range(args.first, args.first + args.seeds):
        result = run_seed(seed, args.output)
        if not result.ok:
            failed.append(seed)
            print(f"seed {seed} failed: {'; '.join(result.failures)}")
    print(
        f"{args.seeds - len(failed)}/{args.seeds} seeds passed in {time.monotonic() - began:.1f} s"
    )
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
