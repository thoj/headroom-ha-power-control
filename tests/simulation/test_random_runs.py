"""Level 2: the always-checked rules hold over random days (``--seeds N``, nightly 1000)."""

from __future__ import annotations

import sys
import time
from pathlib import Path

import pytest

from simulator.random_runs import generate, run_seed
from simulator.runner import run_scenario
from simulator.scenario import scenario_from_dict

OUTPUT = Path(__file__).resolve().parents[2] / "sim-output"


def test_random_seed(seed: int) -> None:
    result = run_seed(seed, OUTPUT)
    assert result.ok, "\n".join([*result.failures, f"timeline: {result.timeline}"])


def test_R6_same_seed_gives_same_run() -> None:
    assert generate(7) == generate(7)
    first, second = run_seed(7), run_seed(7)
    assert first.figures == second.figures


@pytest.mark.skipif(
    sys.gettrace() is not None or "coverage" in sys.modules,
    reason="a traced run (coverage, debugger) cannot measure speed",
)
def test_simulated_day_runs_in_under_1_5_seconds() -> None:
    scenario = scenario_from_dict(
        {
            "name": "one day",
            "start": "2026-01-15T00:00:00",
            "duration_hours": 24,
            "hour_budget_kwh": 5,
            "chargers": [{"name": "garage", "car": {"capacity_kwh": 80, "charge": 10}}],
            "events": [{"at": "17:30", "house_load_w": 6000, "for_minutes": 40}],
        }
    )
    began = time.perf_counter()
    result = run_scenario(scenario)
    assert result.ok, result.failures
    assert time.perf_counter() - began < 1.5  # Simulation.md: Speed
