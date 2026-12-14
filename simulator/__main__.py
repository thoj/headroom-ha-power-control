"""Run scenario files: ``python -m simulator scenarios/*.yaml``."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from .runner import run_scenario
from .scenario import load_scenario


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("files", nargs="+", type=Path)
    parser.add_argument("--output", type=Path, default=Path("sim-output"))
    args = parser.parse_args(argv)
    failed = 0
    for path in args.files:
        result = run_scenario(load_scenario(path), args.output)
        f = result.figures
        to_car = {k: round(v, 1) for k, v in f.energy_to_car_kwh.items()}
        print(
            f"{'PASS' if result.ok else 'FAIL'} {result.scenario.name}: highest hour "
            f"{f.highest_hour_kwh:.2f} kWh, {f.hours_over_budget} over budget, "
            f"updates {f.updates_per_charger}, to car {to_car}"
        )
        for failure in result.failures:
            print(f"    {failure}")
        if result.timeline:
            print(f"    timeline: {result.timeline}")
        failed += not result.ok
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
