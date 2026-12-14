from __future__ import annotations

import pytest

from custom_components.headroom.core.charger import (
    amps_for_power,
    charger_watts_per_amp,
    current_limit_a,
    phases_in_use,
    target_current_a,
    watts_per_amp,
)
from custom_components.headroom.core.model import ChargerConfig, ControlMode, PhaseMode

from .helpers import garage


def test_C11_watts_per_amp() -> None:
    assert watts_per_amp(1, 230) == 230
    assert watts_per_amp(1, 400) == 230
    assert watts_per_amp(3, 230) == 398
    assert watts_per_amp(3, 400) == 693
    with pytest.raises(ValueError, match="phases"):
        watts_per_amp(2, 230)


def test_C11_charger_watts_follow_phase_mode_and_voltage() -> None:
    assert charger_watts_per_amp(garage(phase_mode=PhaseMode.ONE)) == 230
    assert charger_watts_per_amp(garage(voltage=400)) == 693
    assert phases_in_use(garage(phase_mode=PhaseMode.SWITCHABLE)) == 3


def test_U1_amps_round_down_to_whole_amperes() -> None:
    assert amps_for_power(3979, 398) == 9
    assert amps_for_power(3980, 398) == 10
    assert amps_for_power(-100, 398) == 0


def test_C12_target_is_capped_at_maximum_and_never_raised_to_minimum() -> None:
    cfg = garage(max_current_a=16)
    assert target_current_a(20_000, cfg) == 16
    assert target_current_a(398 * 4, cfg) == 4  # Below the minimum: the caller pauses.


def test_current_limit_without_a_reported_limit_is_hardware_maximum() -> None:
    assert current_limit_a(None) == 32
    assert current_limit_a(10.0) == 10
    assert current_limit_a(9.99) == 9


@pytest.mark.parametrize(
    ("kwargs", "match"),
    [
        ({"voltage": 300}, "voltage"),
        ({"min_current_a": 5}, "current"),
        ({"max_current_a": 33}, "current"),
        ({"min_current_a": 16, "max_current_a": 10}, "minimum"),
        ({"priority": 0}, "priority"),
    ],
)
def test_C12_charger_settings_are_checked(kwargs: dict[str, int], match: str) -> None:
    with pytest.raises(ValueError, match=match):
        ChargerConfig(id="g", name="Garage", **kwargs)  # type: ignore[arg-type]


def test_O1_control_mode_defaults_to_full_control() -> None:
    assert garage().control_mode is ControlMode.FULL
