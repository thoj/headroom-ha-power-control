"""Charger arithmetic: power per ampere and current for a power (C11, C12)."""

from __future__ import annotations

import math

from .const import (
    MAX_CURRENT_A,
    WATTS_PER_AMP_1_PHASE,
    WATTS_PER_AMP_3_PHASE_230V,
    WATTS_PER_AMP_3_PHASE_400V,
)
from .model import ChargerConfig, PhaseMode


def phases_in_use(config: ChargerConfig) -> int:
    """Phases the charger runs on. Switchable chargers stay on 3 phases until step 2."""
    # TODO(step 2): switchable chargers move between 1 and 3 phases (C8 to C10).
    return 1 if config.phase_mode is PhaseMode.ONE else 3


def watts_per_amp(phases: int, voltage: int) -> float:
    """C11: 230 W for 1 phase, 398 W for 3 phases at 230 V, 693 W for 3 phases at 400 V."""
    if phases == 1:
        return WATTS_PER_AMP_1_PHASE
    if phases == 3:
        return WATTS_PER_AMP_3_PHASE_400V if voltage == 400 else WATTS_PER_AMP_3_PHASE_230V
    raise ValueError(f"phases must be 1 or 3, not {phases}")


def charger_watts_per_amp(config: ChargerConfig) -> float:
    """Watts per ampere for a charger in its current phase mode."""
    return watts_per_amp(phases_in_use(config), config.voltage)


def amps_for_power(power_w: float, w_per_a: float) -> int:
    """Whole amperes that fit in a power, rounded down (U1: Easee rounds down too)."""
    if power_w <= 0:
        return 0
    return math.floor(power_w / w_per_a + 1e-9)


def current_limit_a(reported_limit_a: float | None) -> int:
    """The limit a charger is held at: its reported limit, or the hardware maximum if none."""
    if reported_limit_a is None:
        return MAX_CURRENT_A
    return math.floor(reported_limit_a + 1e-9)


def target_current_a(available_w: float, config: ChargerConfig) -> int:
    """C12: the current that fits in ``available_w``, capped at the maximum.

    A result below the minimum means the charger must pause. The minimum is never
    raised to fit.
    """
    return min(amps_for_power(available_w, charger_watts_per_amp(config)), config.max_current_a)
