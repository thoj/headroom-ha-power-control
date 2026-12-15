"""N8: dry run, where nothing reaches the chargers, so they never report what Headroom set."""

from __future__ import annotations

from dataclasses import replace
from datetime import timedelta

from custom_components.headroom.core import (
    ChargerStatus,
    ControlState,
    Notify,
    PauseCharger,
    SetChargerLimit,
    as_obeyed,
    step,
)

from .helpers import T0, TEN_S, charging, config, readings

HALF_HOUR = T0 + timedelta(minutes=30)


def _dry_run(meter_w: float, minutes: float, reading_limit: float = 20) -> list[object]:
    """Step as the runtime does in dry run: the charger keeps reporting its own limit."""
    cfg = config(10.0)
    state, sent, now = ControlState(), [], HALF_HOUR
    while now <= HALF_HOUR + timedelta(minutes=minutes):
        real = readings(now, meter_w, {"g": charging(reading_limit)})
        result = step(cfg, state, as_obeyed(state, real))
        state = result.state
        sent += result.commands
        now += TEN_S
    return sent


def test_N8_a_reduction_is_logged_once_and_not_taken_for_another_service() -> None:
    """The real home, 2026-12-15: in dry run Venstre was "reduced from 32 A to 20 A" every
    30 s, and Headroom twice reported another service changing the limits. Without the dry-run
    view this sends 13 A four times, then that notice."""
    sent = _dry_run(meter_w=22000, minutes=10)  # Projected over 10 kWh: reduce to about 13 A.
    limits = [c.current_a for c in sent if isinstance(c, SetChargerLimit)]
    # The house does not respond in dry run, so the cuts go on; each value is sent once.
    assert limits[0] == 13
    assert len(limits) == len(set(limits))
    assert not any(isinstance(c, Notify) for c in sent)


def test_N8_as_obeyed_shows_what_headroom_sent() -> None:
    real = readings(HALF_HOUR, 2000, {"g": charging(32), "d": charging(16)})
    state = ControlState()
    state.charger("g").last_sent_a = 12
    shown = as_obeyed(state, real)
    assert shown.chargers["g"].reported_limit_a == 12
    assert shown.chargers["d"].reported_limit_a == 16  # Nothing sent to it: as it is.
    assert shown.chargers["g"].real == real.chargers["g"]
    assert shown.meter == real.meter
    # A charger Headroom paused shows as waiting to start, as an Easee does after a pause.
    state.charger("g").paused_by_us = True
    paused = as_obeyed(state, real).chargers["g"]
    assert paused.status is ChargerStatus.CONNECTED
    assert as_obeyed(state, replace(real, chargers={})).chargers == {}


def test_N8_a_pause_in_dry_run_is_sent_once() -> None:
    sent = _dry_run(meter_w=60000, minutes=10)
    assert len([c for c in sent if isinstance(c, PauseCharger)]) == 1


def test_N8_O12_changes_by_others_are_logged_from_the_real_reading() -> None:
    """The real home, 2026-12-15: Venstre was plugged in, Easee set 32 A, Headroom's dry run
    "sent" 13 A, and 0.4 s later Tibber set 4 A. The card kept showing 32 A from others."""
    cfg, state, now = config(10.0), ControlState(), HALF_HOUR
    for limit in (32, 4, 4):
        real = readings(now, 22000, {"g": charging(limit)})
        result = step(cfg, state, as_obeyed(state, real))
        state, now = result.state, now + TEN_S
        if limit == 32:
            assert any(isinstance(c, SetChargerLimit) for c in result.commands)
    assert [(c.from_a, c.to_a) for c in state.charger("g").limit_changes] == [(32, 4)]
