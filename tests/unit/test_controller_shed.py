"""Loads and thermostats in the control step (L1 to L9, T1 to T11, K2, K9, control order)."""

from __future__ import annotations

import json
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta

import pytest

from custom_components.headroom.core import (
    BudgetConfig,
    ChargerConfig,
    ChargerReading,
    ChargerStatus,
    Command,
    ControlConfig,
    ControlState,
    LoadConfig,
    LoadReading,
    MeterReading,
    Notify,
    PauseCharger,
    Readings,
    ResumeCharger,
    SetChargerLimit,
    SetThermostat,
    StepResult,
    ThermostatConfig,
    ThermostatReading,
    TurnOffLoad,
    TurnOnLoad,
    step,
)

from .helpers import T0, TEN_S

W3 = 398.0


@dataclass
class Switch:
    rated_w: float
    is_on: bool = True
    available: bool = True
    power_entity: bool = True
    idle: bool = False

    def power(self) -> float:
        return self.rated_w if self.is_on and not self.idle else 0.0

    def reading(self) -> LoadReading:
        if not self.available:
            return LoadReading(None)
        return LoadReading(self.is_on, self.power() if self.power_entity else None)


@dataclass
class Room:
    rated_w: float
    target_c: float = 21.0
    room_c: float = 20.0
    mode: str = "heat"
    available: bool = True

    def heating(self) -> bool:
        return self.mode == "heat" and self.room_c < self.target_c

    def reading(self) -> ThermostatReading:
        if not self.available:
            return ThermostatReading("unavailable", None, available=False)
        return ThermostatReading(self.mode, self.target_c, self.room_c, self.heating())


@dataclass
class Home:
    """A house whose readings follow the commands the step sends."""

    config: ControlConfig
    house_w: float = 2000.0
    switches: dict[str, Switch] = field(default_factory=dict)
    rooms: dict[str, Room] = field(default_factory=dict)
    charger_a: dict[str, float | None] = field(default_factory=dict)
    paused: set[str] = field(default_factory=set)
    state: ControlState = field(default_factory=ControlState)
    now: datetime = T0
    sent: list[tuple[datetime, Command]] = field(default_factory=list)
    result: StepResult | None = None

    def charger_reading(self, cid: str) -> ChargerReading:
        if cid in self.paused:
            return ChargerReading(ChargerStatus.CONNECTED, 0.0, self.charger_a[cid])
        limit = self.charger_a[cid]
        return ChargerReading(ChargerStatus.CHARGING, (limit or 32) * W3, limit)

    def meter_w(self) -> float:
        chargers = sum(self.charger_reading(cid).power_w or 0.0 for cid in self.charger_a)
        loads = sum(s.power() for s in self.switches.values())
        rooms = sum(r.rated_w for r in self.rooms.values() if r.heating())
        return self.house_w + chargers + loads + rooms

    def tick(self) -> StepResult:
        readings = Readings(
            self.now,
            MeterReading(self.meter_w(), self.now),
            {cid: self.charger_reading(cid) for cid in self.charger_a},
            {},
            {lid: s.reading() for lid, s in self.switches.items()},
            {tid: r.reading() for tid, r in self.rooms.items()},
        )
        result = step(self.config, self.state, readings)
        self.state, self.result = result.state, result
        for command in result.commands:
            self.sent.append((self.now, command))
            self.apply(command)
        self.now += TEN_S
        return result

    def apply(self, command: Command) -> None:
        match command:
            case TurnOffLoad(load_id=lid):
                self.switches[lid].is_on = False
            case TurnOnLoad(load_id=lid):
                self.switches[lid].is_on = True
            case SetThermostat(thermostat_id=tid, target_c=target):
                self.rooms[tid].target_c = target
            case SetChargerLimit(charger_id=cid, current_a=amps):
                self.charger_a[cid] = amps
            case PauseCharger(charger_id=cid):
                self.paused.add(cid)
            case ResumeCharger(charger_id=cid, current_a=amps):
                self.paused.discard(cid)
                self.charger_a[cid] = amps

    def run(self, minutes: float) -> None:
        end = self.now + timedelta(minutes=minutes)
        while self.now < end:
            self.tick()

    def commands(self, kind: type, since: datetime | None = None) -> list[Command]:
        return [c for at, c in self.sent if isinstance(c, kind) and (since is None or at >= since)]

    def view(self, iid: str) -> str:
        assert self.result is not None
        views = {**self.result.status.loads, **self.result.status.thermostats}
        return views[iid].state


WATER = LoadConfig("water", "Water heater", 2000, shed_order=1)
FLOOR = LoadConfig("floor", "Floor heating", 1500, shed_order=3)
LIVING = ThermostatConfig("living", "Living room", 1000, shed_order=2)


def home(
    *,
    budget: float = 10.0,
    loads: tuple[LoadConfig, ...] = (WATER,),
    thermostats: tuple[ThermostatConfig, ...] = (),
    chargers: tuple[ChargerConfig, ...] = (),
    house_w: float = 2000.0,
    **kwargs: object,
) -> Home:
    config = ControlConfig(
        BudgetConfig(budget),
        chargers,
        loads=loads,
        thermostats=thermostats,
        **kwargs,  # type: ignore[arg-type]
    )
    return Home(
        config,
        house_w,
        switches={x.id: Switch(x.rated_power_w) for x in loads},
        rooms={x.id: Room(x.rated_power_w) for x in thermostats},
        charger_a={c.id: None for c in chargers},
    )


# ---------------------------------------------------------------- configuration


def test_config_rejects_a_load_and_thermostat_with_one_id() -> None:
    with pytest.raises(ValueError, match="unique"):
        home(loads=(WATER,), thermostats=(replace(LIVING, id="water"),))


def test_L1_T1_no_loads_and_no_thermostats() -> None:
    h = home(loads=())
    h.run(1)
    assert h.result is not None
    assert h.result.status.loads == {}
    assert h.result.status.thermostats == {}


# ---------------------------------------------------------------- loads


def test_L3_T5_shed_in_one_order_across_loads_and_thermostats() -> None:
    h = home(loads=(WATER, FLOOR), thermostats=(LIVING,), house_w=4000)
    h.run(0.5)
    assert [h.view(i) for i in ("water", "living", "floor")] == ["normal"] * 3
    h.house_w = 8000  # Room for the floor heating only: the water heater and the room go.
    h.run(0.5)
    assert [h.view(i) for i in ("water", "living", "floor")] == ["shed", "shed", "normal"]
    reasons = [c.reason for _, c in h.sent]
    assert reasons[0].startswith("Water heater turned off: projected")
    assert reasons[1].startswith("Living room turned down from 21.0 to 18.0 °C: projected")


def test_L3_L4_restored_in_reverse_order_with_room_for_power_and_margin() -> None:
    h = home(loads=(WATER, FLOOR), thermostats=(LIVING,), house_w=11000)
    h.run(0.5)
    assert all(h.view(i) == "shed" for i in ("water", "living", "floor"))
    restored_at = h.now
    h.house_w = 4000
    h.run(10)
    on = h.commands(TurnOnLoad) + h.commands(SetThermostat, restored_at)
    order = [
        c.load_id if isinstance(c, TurnOnLoad) else c.thermostat_id  # type: ignore[attr-defined]
        for _, c in sorted(((at, c) for at, c in h.sent if c in on), key=lambda x: x[0])
    ]
    assert order == ["floor", "living", "water"]
    first = next(at for at, c in h.sent if c in on)
    assert first - restored_at >= timedelta(seconds=60)  # increase hold.


def test_L4_not_restored_without_room_for_the_margin() -> None:
    h = home(house_w=10000)  # 12 kW with the water heater: shed.
    h.run(0.5)
    assert h.view("water") == "shed"
    # Room for 2000 W but not the 0.3 kWh margin over the hour left.
    h.house_w = 7900
    h.run(10)
    assert h.commands(TurnOnLoad) == []
    h.house_w = 7000
    h.run(5)
    assert len(h.commands(TurnOnLoad)) == 1


def test_L2_a_load_is_shed_only_when_on_and_drawing() -> None:
    h = home(house_w=11000)
    h.switches["water"].idle = True  # On, but its thermostat is satisfied.
    h.run(1)
    assert h.commands(TurnOffLoad) == []
    assert h.view("water") == "normal"


def test_L5_maximum_off_turns_it_on_and_protects_it() -> None:
    water = replace(WATER, max_off=timedelta(minutes=30), min_on=timedelta(minutes=15))
    h = home(loads=(water,), house_w=9000)
    h.run(0.5)
    shed_at = h.sent[0][0]
    h.run(31)
    on = [(at, c) for at, c in h.sent if isinstance(c, TurnOnLoad)]
    assert len(on) == 1
    assert on[0][0] - shed_at == timedelta(minutes=30)
    assert on[0][1].reason == "Water heater turned back on: off for 30 min, its maximum"
    assert h.view("water") == "protected"
    h.run(13)
    assert len(h.commands(TurnOffLoad)) == 1  # Not shed again while protected.


def test_L6_a_load_off_by_a_person_is_never_turned_on() -> None:
    h = home(house_w=1000)
    h.switches["water"].is_on = False
    h.run(30)
    assert h.commands(TurnOnLoad) == []
    assert h.view("water") == "skipped"


def test_L7_a_person_turning_a_shed_load_on_is_left_alone_for_the_hour() -> None:
    h = home(house_w=9000)
    h.run(0.5)
    assert h.view("water") == "shed"
    h.switches["water"].is_on = True  # By hand, at 18:00:30.
    h.run(1)
    assert h.view("water") == "hands off"
    h.run(58)
    assert len(h.commands(TurnOffLoad)) == 1
    h.run(1.5)  # The next hour: shed again.
    assert len(h.commands(TurnOffLoad)) == 2


def test_L9_an_unavailable_switch_is_skipped_and_reported() -> None:
    h = home(house_w=11000)
    h.switches["water"].available = False
    h.run(1)
    assert h.commands(TurnOffLoad) == []
    assert h.view("water") == "skipped"


def test_L8_T10_shed_loads_and_stored_targets_survive_a_restart() -> None:
    h = home(thermostats=(LIVING,), house_w=11000)
    h.rooms["living"].target_c = 21.5
    h.run(0.5)
    assert h.view("water") == h.view("living") == "shed"
    h.state = ControlState.from_dict(json.loads(json.dumps(h.state.to_dict())))
    h.house_w = 3000
    h.run(8)  # The water heater's minimum off time, then the increase hold.
    assert len(h.commands(TurnOnLoad)) == 1
    assert h.rooms["living"].target_c == 21.5


# ---------------------------------------------------------------- thermostats


@pytest.mark.parametrize(
    ("thermostat", "expected"),
    [(LIVING, 18.0), (replace(LIVING, setback_c=16.0), 16.0)],
)
def test_T2_turned_down_by_degrees_or_to_the_setback(
    thermostat: ThermostatConfig, expected: float
) -> None:
    h = home(loads=(), thermostats=(thermostat,), house_w=11000)
    h.run(0.5)
    assert h.rooms["living"].target_c == expected


def test_T2_never_turned_up_by_a_setback_above_the_target() -> None:
    h = home(loads=(), thermostats=(replace(LIVING, setback_c=22.0),), house_w=11000)
    h.run(1)
    assert h.commands(SetThermostat) == []


def test_T3_T6_restores_exactly_the_target_it_found() -> None:
    h = home(loads=(), thermostats=(LIVING,), house_w=11000)
    h.rooms["living"].target_c = 21.5
    h.run(0.5)
    assert h.rooms["living"].target_c == 18.5
    h.house_w = 3000
    h.run(5)
    restore = h.commands(SetThermostat)[-1]
    assert isinstance(restore, SetThermostat)
    assert restore.target_c == 21.5
    assert restore.reason.startswith("Living room restored to 21.5 °C")


def test_T4_turned_down_only_while_heating() -> None:
    h = home(loads=(), thermostats=(LIVING,), house_w=11000)
    h.rooms["living"].room_c = 21.5  # Warm enough: not heating.
    h.run(1)
    assert h.commands(SetThermostat) == []


def test_T7_room_below_the_lowest_temperature_restores_and_protects() -> None:
    h = home(loads=(), thermostats=(LIVING,), house_w=11000)
    h.run(0.5)
    h.rooms["living"].room_c = 15.9
    h.run(0.5)
    restore = h.commands(SetThermostat)[-1]
    assert isinstance(restore, SetThermostat)
    assert restore.target_c == 21.0
    assert restore.reason == "Living room restored to 21.0 °C: room at 15.9 °C, below 16.0"
    assert h.view("living") == "protected"
    h.run(14)
    assert len(h.commands(SetThermostat)) == 2


def test_T8_maximum_time_turned_down_restores_it() -> None:
    h = home(loads=(), thermostats=(replace(LIVING, max_down=timedelta(minutes=20)),))
    h.house_w = 11000
    h.run(21)
    restore = h.commands(SetThermostat)[1]
    assert isinstance(restore, SetThermostat)
    assert restore.reason == "Living room restored to 21.0 °C: turned down for 20 min, its maximum"


def test_T9_a_target_set_by_hand_stands_for_the_hour() -> None:
    h = home(loads=(), thermostats=(LIVING,), house_w=11000)
    h.run(0.5)
    h.rooms["living"].target_c = 23.0
    h.house_w = 3000
    h.run(30)
    assert len(h.commands(SetThermostat)) == 1
    assert h.rooms["living"].target_c == 23.0
    assert h.view("living") == "hands off"


@pytest.mark.parametrize("change", ["off", "unavailable"])
def test_T11_off_or_unavailable_thermostats_are_skipped(change: str) -> None:
    h = home(loads=(), thermostats=(LIVING,), house_w=11000)
    if change == "off":
        h.rooms["living"].mode = "off"
    else:
        h.rooms["living"].available = False
    h.run(1)
    assert h.commands(SetThermostat) == []
    assert h.view("living") == "skipped"


# ---------------------------------------------------------------- control order


def test_control_order_charger_reduced_to_minimum_before_a_load_is_shed() -> None:
    h = home(chargers=(ChargerConfig("g", "Garage"),), house_w=1000)
    h.charger_a["g"] = 16
    h.run(0.5)
    assert h.charger_a["g"] == 16
    h.house_w = 3500  # Room for the water heater, but not for 16 A as well.
    h.run(1)
    assert h.view("water") == "normal"
    assert 6 <= (h.charger_a["g"] or 0) < 16
    assert "g" not in h.paused


def test_control_order_load_shed_before_the_charger_pauses() -> None:
    h = home(chargers=(ChargerConfig("g", "Garage"),), house_w=6000)
    h.charger_a["g"] = 6
    h.run(1)
    assert h.view("water") == "shed"
    assert "g" not in h.paused


def test_K9_charger_paused_before_a_load_is_shed() -> None:
    h = home(chargers=(ChargerConfig("g", "Garage"),), house_w=6000, shed_after_pause=True)
    h.charger_a["g"] = 6
    h.run(1)
    assert "g" in h.paused
    assert h.view("water") == "normal"


def test_K2_house_load_excludes_controllable_loads() -> None:
    h = home(house_w=3000)
    h.run(0.5)
    assert h.result is not None
    assert h.result.status.house_w == pytest.approx(3000)


def test_control_order_step_5_notifies_once_an_hour_when_nothing_is_left() -> None:
    h = home(thermostats=(LIVING,), house_w=14000)
    h.run(59)
    notices = [c for c in h.commands(Notify) if "Nothing more" in c.reason]  # type: ignore[attr-defined]
    assert len(notices) == 1
    assert notices[0].reason.startswith(  # type: ignore[attr-defined]
        "Nothing more can be reduced: projected"
    )
    h.run(2)
    notices = [c for c in h.commands(Notify) if "Nothing more" in c.reason]  # type: ignore[attr-defined]
    assert len(notices) == 2


def test_control_order_no_notice_while_a_load_can_still_be_shed() -> None:
    h = home(house_w=8500)
    h.run(5)
    assert h.view("water") == "shed"
    assert h.commands(Notify) == []


def test_safe_mode_sheds_nothing() -> None:
    h = home(house_w=11000)
    h.tick()
    meter_lost = Readings(
        h.now + timedelta(minutes=5), None, {}, {}, {"water": LoadReading(True, 2000)}
    )
    result = step(h.config, h.state, meter_lost)
    assert result.status.safe_mode
    assert not [c for c in result.commands if isinstance(c, TurnOffLoad)]


@pytest.mark.parametrize(
    ("reading", "heating"),
    [
        (ThermostatReading("heat", 21.0, 22.0, heating=False, power_w=900.0), True),
        (ThermostatReading("heat", 21.0, 20.0, heating=True, power_w=0.0), False),
        (ThermostatReading("heat", 21.0, 22.0, heating=True), True),
        (ThermostatReading("heat", 21.0, 20.0), True),
        (ThermostatReading("heat", 21.0, 21.5), False),
        (ThermostatReading("heat", 21.0, None), False),
    ],
)
def test_T4_heating_from_power_then_state_then_room(
    reading: ThermostatReading, heating: bool
) -> None:
    from custom_components.headroom.core.shed import _heating

    assert _heating(reading) is heating
