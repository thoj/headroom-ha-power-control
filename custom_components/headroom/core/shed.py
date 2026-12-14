"""Sheddable loads and thermostats: what may be shed or restored this step (L1 to L9, T1 to T11).

``classify`` looks at every load and thermostat, handles what happens whatever the budget
(a person stepping in, the maximum off time, the room floor), and returns the ones the
control order may shed or restore. ``shed`` and ``restore`` make the commands.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta

from .const import DRAWING_W
from .model import (
    Command,
    ControlConfig,
    LoadConfig,
    LoadReading,
    LoadView,
    SetThermostat,
    ThermostatConfig,
    ThermostatReading,
    TurnOffLoad,
    TurnOnLoad,
)
from .state import ControlState, ShedState

HEAT = "heat"
# A thermostat target counts as changed by a person when it differs by more than this.
TARGET_TOLERANCE_C = 0.05


@dataclass
class Item:
    """One load or thermostat in this step.

    ``controllable`` items may be shed (they are on and drawing) or restored (the addon
    shed them). ``power_w`` is what an on item draws now, counted out of the house load
    (K2); ``claim_w`` is what keeping it costs: its present draw, or its rated power if
    the addon has it shed.
    """

    id: str
    name: str
    kind: str  # "load" or "thermostat"
    order: int
    shed_order: int
    ss: ShedState
    controllable: bool
    power_w: float
    claim_w: float
    view: LoadView
    load: LoadConfig | None = None
    thermostat: ThermostatConfig | None = None
    down_to_c: float | None = None
    found_target_c: float | None = None


def _protected(ss: ShedState, now: datetime) -> bool:
    return ss.protected_until is not None and now < ss.protected_until


def _hands_off(ss: ShedState, now: datetime) -> bool:
    return ss.hands_off_until is not None and now < ss.hands_off_until


def classify(
    config: ControlConfig,
    st: ControlState,
    loads: Mapping[str, LoadReading],
    thermostats: Mapping[str, ThermostatReading],
    now: datetime,
    window_end: datetime,
    commands: list[Command],
) -> list[Item]:
    """Every load and thermostat, in the order added, after the budget-free rules."""
    items: list[Item] = []
    for order, load in enumerate(config.loads):
        items.append(
            _load(load, st.item(load.id), loads.get(load.id), now, window_end, order, commands)
        )
    offset = len(config.loads)
    for order, thermostat in enumerate(config.thermostats):
        reading = thermostats.get(thermostat.id)
        ss = st.item(thermostat.id)
        items.append(
            _thermostat(thermostat, ss, reading, now, window_end, offset + order, commands)
        )
    return items


def _load(
    load: LoadConfig,
    ss: ShedState,
    reading: LoadReading | None,
    now: datetime,
    window_end: datetime,
    order: int,
    commands: list[Command],
) -> Item:
    def item(controllable: bool, power: float, claim: float, view: str) -> Item:
        return Item(
            load.id,
            load.name,
            "load",
            order,
            load.shed_order,
            ss,
            controllable,
            power,
            claim,
            LoadView(view),
            load=load,
        )

    if reading is None or reading.is_on is None:
        return item(False, 0.0, 0.0, "skipped")  # L9: unavailable, reported as skipped.
    if ss.shed and reading.is_on:  # L7: a person turned it back on.
        ss.shed = False
        ss.shed_at = None
        ss.hands_off_until = window_end
    if ss.shed and ss.shed_at is not None and now - ss.shed_at >= load.max_off:
        # L5: off for its maximum time: back on and protected; chargers give way instead.
        commands.append(
            TurnOnLoad(
                load.id,
                f"{load.name} turned back on: off for {_minutes(load.max_off)}, its maximum",
            )
        )
        _restored(ss, now, load.min_on)
        return item(False, load.rated_power_w, 0.0, "protected")
    if ss.shed:
        return item(True, 0.0, load.rated_power_w, "shed")
    draw = load.rated_power_w if reading.power_w is None else max(reading.power_w, 0.0)
    if _hands_off(ss, now):
        return item(False, draw if reading.is_on else 0.0, 0.0, "hands off")
    if not reading.is_on:
        return item(False, 0.0, 0.0, "skipped")  # L6: off by a person; never turned on.
    if _protected(ss, now):
        return item(False, draw, 0.0, "protected")
    if reading.power_w is not None and reading.power_w < DRAWING_W:
        return item(False, draw, 0.0, "normal")  # L2: idle, so shedding frees nothing.
    return item(True, draw, draw, "normal")


def _thermostat(
    thermostat: ThermostatConfig,
    ss: ShedState,
    reading: ThermostatReading | None,
    now: datetime,
    window_end: datetime,
    order: int,
    commands: list[Command],
) -> Item:
    def item(
        controllable: bool, power: float, claim: float, view: str, down: float | None = None
    ) -> Item:
        return Item(
            thermostat.id,
            thermostat.name,
            "thermostat",
            order,
            thermostat.shed_order,
            ss,
            controllable,
            power,
            claim,
            LoadView(view, ss.stored_target_c),
            thermostat=thermostat,
            down_to_c=down,
        )

    usable = (
        reading is not None
        and reading.available
        and reading.hvac_mode == HEAT
        and reading.target_c is not None
    )
    if not usable:
        if ss.shed and reading is not None and reading.available:
            _forget(ss, window_end)  # T11: a person changed the mode; leave it alone.
        return item(False, 0.0, 0.0, "skipped")
    assert reading is not None and reading.target_c is not None
    target = reading.target_c
    if (
        ss.shed
        and ss.set_target_c is not None
        and abs(target - ss.set_target_c) > TARGET_TOLERANCE_C
    ):
        _forget(ss, window_end)  # T9: a person set a new target; that value stands.
    if ss.shed:
        cold = reading.room_c is not None and reading.room_c < thermostat.lowest_room_c
        too_long = ss.shed_at is not None and now - ss.shed_at >= thermostat.max_down
        if cold or too_long:  # T7, T8: restore and protect it; chargers give way instead.
            why = (
                f"room at {reading.room_c:.1f} °C, below {thermostat.lowest_room_c:.1f}"
                if cold and reading.room_c is not None
                else f"turned down for {_minutes(thermostat.max_down)}, its maximum"
            )
            restore = ss.stored_target_c if ss.stored_target_c is not None else target
            commands.append(
                SetThermostat(
                    thermostat.id,
                    restore,
                    f"{thermostat.name} restored to {restore:.1f} °C: {why}",
                )
            )
            _restored(ss, now, thermostat.min_normal)
            return item(False, thermostat.rated_power_w, 0.0, "protected")
        return item(True, 0.0, thermostat.rated_power_w, "shed")

    heating = _heating(reading)
    draw = (
        max(reading.power_w, 0.0)
        if reading.power_w is not None
        else (thermostat.rated_power_w if heating else 0.0)
    )
    if _hands_off(ss, now):
        return item(False, draw, 0.0, "hands off")
    if _protected(ss, now):
        return item(False, draw, 0.0, "protected")
    down = (
        thermostat.setback_c
        if thermostat.setback_c is not None
        else target - thermostat.turn_down_c
    )
    room_ok = reading.room_c is None or reading.room_c >= thermostat.lowest_room_c
    if not heating or down >= target or not room_ok:
        return item(False, draw, 0.0, "normal")  # T4, T7: nothing to gain, or too cold.
    result = item(True, draw, draw, "normal", down)
    result.found_target_c = target
    return result


def _heating(reading: ThermostatReading) -> bool:
    """T4: from the power entity, else the heating state, else the room against the target."""
    if reading.power_w is not None:
        return reading.power_w >= DRAWING_W
    if reading.heating is not None:
        return reading.heating
    return (
        reading.room_c is not None
        and reading.target_c is not None
        and reading.room_c < reading.target_c
    )


def _restored(ss: ShedState, now: datetime, protect: timedelta) -> None:
    ss.shed = False
    ss.shed_at = None
    ss.stored_target_c = None
    ss.set_target_c = None
    ss.restore_since = None
    ss.protected_until = now + protect


def _forget(ss: ShedState, window_end: datetime) -> None:
    ss.shed = False
    ss.shed_at = None
    ss.stored_target_c = None
    ss.set_target_c = None
    ss.restore_since = None
    ss.hands_off_until = window_end


def shed(item: Item, now: datetime, against: str) -> Command:
    """Turn a load off or a thermostat down (L1, T2)."""
    ss = item.ss
    ss.shed = True
    ss.shed_at = now
    ss.restore_since = None
    item.view = LoadView("shed", item.view.restore_target_c)
    if item.load is not None:
        return TurnOffLoad(item.id, f"{item.name} turned off: {against}")
    assert item.thermostat is not None and item.down_to_c is not None
    assert item.found_target_c is not None
    ss.stored_target_c = item.found_target_c  # T3: restored exactly.
    ss.set_target_c = item.down_to_c
    item.view = LoadView("shed", ss.stored_target_c)
    return SetThermostat(
        item.id,
        item.down_to_c,
        f"{item.name} turned down from {ss.stored_target_c:.1f} to {item.down_to_c:.1f} °C: "
        f"{against}",
    )


def restore(item: Item, now: datetime, against: str) -> Command:
    """Turn a load back on, or give a thermostat its stored target (L4, T3, T6)."""
    ss = item.ss
    if item.load is not None:
        _restored(ss, now, item.load.min_on)
        item.view = LoadView("normal")
        return TurnOnLoad(item.id, f"{item.name} turned back on: {against}")
    assert item.thermostat is not None
    target = ss.stored_target_c
    assert target is not None
    _restored(ss, now, timedelta(0))
    item.view = LoadView("normal")
    return SetThermostat(item.id, target, f"{item.name} restored to {target:.1f} °C: {against}")


def may_restore(item: Item, now: datetime) -> bool:
    """A load stays off for its minimum off time (L4). Thermostats have no minimum."""
    if item.load is None or item.ss.shed_at is None:
        return True
    return now - item.ss.shed_at >= item.load.min_off


def _minutes(delta: timedelta) -> str:
    return f"{delta.total_seconds() / 60:.0f} min"
