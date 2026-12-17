"""Phases, phase switching and the safety net on the Easee circuit (C6 to C11, U5 to U10)."""

from __future__ import annotations

import json
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta

import pytest

from custom_components.headroom.chargers.easee_actions import to_service_call
from custom_components.headroom.core import (
    BudgetConfig,
    ChargerConfig,
    ChargerReading,
    ChargerStatus,
    CircuitConfig,
    Command,
    ControlConfig,
    ControlState,
    MeterReading,
    PauseCharger,
    PhaseMode,
    Readings,
    SetChargerLimit,
    SetChargerPhaseMode,
    SetCircuitLimit,
    SetCircuitOfflineLimit,
    StepResult,
    setup_commands,
    step,
)
from custom_components.headroom.core.circuit import circuits, phases_for, phases_seen

from .helpers import T0, TEN_S

GARAGE = ChargerConfig("g", "Garage")
SWITCH = ChargerConfig("g", "Garage", phase_mode=PhaseMode.SWITCHABLE)


def cfg(*chargers: ChargerConfig, budget: float = 10.0, **kwargs: object) -> ControlConfig:
    return ControlConfig(BudgetConfig(budget), chargers or (GARAGE,), **kwargs)  # type: ignore[arg-type]


# ---------------------------------------------------------------- settings and setup


def test_C8_a_circuit_mixing_switchable_and_fixed_chargers_is_refused() -> None:
    with pytest.raises(ValueError, match="all chargers on a circuit must be switchable"):
        ControlConfig(
            BudgetConfig(10.0),
            (replace(SWITCH, circuit_id="c"), ChargerConfig("d", "Drive", circuit_id="c")),
            circuits=(CircuitConfig("c", 20),),
        )


@pytest.mark.parametrize("ttl", [timedelta(minutes=1), timedelta(seconds=150)])
def test_U6_time_to_live_is_whole_minutes_of_at_least_two(ttl: timedelta) -> None:
    with pytest.raises(ValueError, match="time to live"):
        cfg(circuit_ttl=ttl)


def test_C7_U7_setup_sets_phase_modes_and_offline_limits() -> None:
    config = ControlConfig(
        BudgetConfig(10.0),
        (
            ChargerConfig("h", "Høyre", phase_mode=PhaseMode.SWITCHABLE, circuit_id="c"),
            ChargerConfig(
                "v", "Venstre", phase_mode=PhaseMode.SWITCHABLE, circuit_id="c", min_current_a=8
            ),
            ChargerConfig("g", "Garage", phase_mode=PhaseMode.ONE),
        ),
        circuits=(CircuitConfig("c", 20),),
    )
    commands = setup_commands(config)
    modes = {c.charger_id: c.phase_mode for c in commands if isinstance(c, SetChargerPhaseMode)}
    assert modes == {"h": PhaseMode.SWITCHABLE, "v": PhaseMode.SWITCHABLE, "g": PhaseMode.ONE}
    offline = {
        c.circuit_id: c.currents_a for c in commands if isinstance(c, SetCircuitOfflineLimit)
    }
    assert offline == {"c": (8, 8, 8), "charger:g": (6, 6, 6)}  # The highest minimum.


def test_U7_offline_limit_can_be_set() -> None:
    commands = setup_commands(cfg(offline_limit_a=10))
    assert [c.currents_a for c in commands if isinstance(c, SetCircuitOfflineLimit)] == [
        (10, 10, 10)
    ]


def test_U10_no_offline_limit_without_the_safety_net() -> None:
    commands = setup_commands(cfg(safety_net=False))
    assert not [c for c in commands if isinstance(c, SetCircuitOfflineLimit)]


def test_C2_easee_actions_for_the_circuit_and_phase_mode() -> None:
    call = to_service_call(SetCircuitLimit("c", "h", (20, 0, 0), 15, "r"), "h")
    assert (call.service, call.data) == (
        "set_circuit_dynamic_limit",
        {"charger_id": "h", "current_p1": 20, "current_p2": 0, "current_p3": 0, "time_to_live": 15},
    )
    call = to_service_call(SetChargerPhaseMode("h", PhaseMode.SWITCHABLE, "r"), "h")
    assert call.data["phase_mode"] == "auto_phase"
    call = to_service_call(SetCircuitOfflineLimit("c", "h", (6, 6, 6), "r"), "h")
    assert call.service == "set_circuit_offline_limit"


def test_U5_charger_limit_is_sent_with_no_time_to_live() -> None:
    call = to_service_call(SetChargerLimit("g", 10, "r"), "g")
    assert "time_to_live" not in call.data


def test_a_lone_charger_is_a_circuit_of_its_own_rated_at_its_maximum() -> None:
    (circuit,) = circuits(cfg(replace(GARAGE, max_current_a=20)))
    assert (circuit.id, circuit.rating_a) == ("charger:g", 20)


# ---------------------------------------------------------------- phases in use


@pytest.mark.parametrize(
    ("power", "current", "expected"),
    [
        (2300, 10, 1),  # 230 W per ampere
        (3980, 10, 3),  # 3 phases on a 230 V IT grid
        (6930, 10, 3),  # 3 phases on a 400 V TN grid
        (300, 10, None),  # too little power to tell
        (2300, None, None),  # no current reported
        (2300, 0.5, None),
    ],
)
def test_C11_phases_seen_from_power_and_current(
    power: float, current: float | None, expected: int | None
) -> None:
    reading = ChargerReading(ChargerStatus.CHARGING, power, 10, current_a=current)
    assert phases_seen(reading) == expected


def test_C6_phases_follow_mode_circuit_and_what_is_seen() -> None:
    assert phases_for(replace(GARAGE, phase_mode=PhaseMode.ONE), 3, None) == 1
    assert phases_for(GARAGE, 1, None) == 3  # A fixed 3 phase charger ignores the circuit.
    assert phases_for(SWITCH, 1, None) == 1
    assert phases_for(GARAGE, 3, 1) == 1  # A car that charges on 1 phase only.


# ---------------------------------------------------------------- in the control step


@dataclass
class Bay:
    """One charger whose readings follow the limits sent; phases follow the circuit."""

    config: ControlConfig
    house_w: float
    car_phases: int = 3
    limit: float | None = None
    paused: bool = False
    circuit_phases: int = 3
    reports_current: bool = True
    online: bool = True
    status: ChargerStatus = ChargerStatus.CHARGING
    state: ControlState = field(default_factory=ControlState)
    now: datetime = T0
    sent: list[tuple[datetime, Command]] = field(default_factory=list)
    result: StepResult | None = None

    def phases(self) -> int:
        return min(self.car_phases, self.circuit_phases)

    def reading(self) -> ChargerReading:
        if not self.online:
            return ChargerReading(ChargerStatus.UNAVAILABLE, online=False)
        if self.paused or self.status is not ChargerStatus.CHARGING:
            status = (
                self.status
                if self.status is not ChargerStatus.CHARGING
                else ChargerStatus.CONNECTED
            )
            return ChargerReading(status, 0.0, self.limit)
        amps = min(self.limit or 32, 16)
        w_per_a = 230 if self.phases() == 1 else 398
        current = float(amps) if self.reports_current else None
        return ChargerReading(ChargerStatus.CHARGING, amps * w_per_a, self.limit, current_a=current)

    def tick(self) -> None:
        reading = self.reading()
        meter = self.house_w + reading.power_w
        result = step(
            self.config,
            self.state,
            Readings(self.now, MeterReading(meter, self.now), {"g": reading}),
        )
        self.state, self.result = result.state, result
        for command in result.commands:
            self.sent.append((self.now, command))
            match command:
                case SetChargerLimit(current_a=amps):
                    self.limit = amps
                case PauseCharger():
                    self.paused = True
                case SetCircuitLimit(currents_a=(_p1, p2, p3)):
                    self.circuit_phases = 1 if min(p2, p3) < 6 else 3
        self.now += TEN_S

    def run(self, minutes: float) -> None:
        end = self.now + timedelta(minutes=minutes)
        while self.now < end:
            self.tick()

    def circuit_sent(self) -> list[tuple[datetime, SetCircuitLimit]]:
        return [(at, c) for at, c in self.sent if isinstance(c, SetCircuitLimit)]


def test_U6_safety_net_set_at_once_and_renewed_before_it_runs_out() -> None:
    bay = Bay(cfg(), 2000)
    bay.run(31)
    sent = bay.circuit_sent()
    assert [at - T0 for at, _ in sent] == [
        timedelta(0),
        timedelta(minutes=10),
        timedelta(minutes=20),
        timedelta(minutes=30),
    ]
    assert sent[0][1].currents_a == (16, 16, 16)
    assert sent[0][1].ttl_minutes == 15
    assert sent[0][1].reason == "Safety net set for Garage: 16/16/16 A for 15 min"
    assert sent[1][1].reason == "Safety net renewed for Garage: 16/16/16 A for 15 min"
    assert not sent[0][1].routine
    assert sent[1][1].routine


def test_N4_a_renewal_is_not_the_last_action() -> None:
    bay = Bay(cfg(), 2000)
    bay.run(1)
    first = bay.state.last_reason
    assert first == "Safety net set for Garage: 16/16/16 A for 15 min"
    bay.run(30)
    assert len(bay.circuit_sent()) == 4  # renewed three times
    assert bay.state.last_reason == first


def test_U8_renewal_is_the_only_update_when_nothing_changes() -> None:
    bay = Bay(cfg(), 2000, limit=16)
    bay.run(1)
    since = bay.now
    bay.run(30)
    later = [c for at, c in bay.sent if at >= since]
    assert later and all(isinstance(c, SetCircuitLimit) and "renewed" in c.reason for c in later)


def test_U10_no_circuit_limit_with_the_safety_net_off() -> None:
    bay = Bay(cfg(safety_net=False), 2000)
    bay.run(30)
    assert bay.circuit_sent() == []


def test_U9_sent_again_when_a_charger_is_back_after_a_restart() -> None:
    bay = Bay(cfg(), 2000)
    bay.run(2)
    bay.online = False
    bay.run(1)
    bay.online, bay.limit = True, None  # A reboot clears the charger limit.
    back = bay.now
    bay.run(0.5)
    again = [(at, c) for at, c in bay.circuit_sent() if at >= back]
    assert again and again[0][0] == back
    assert again[0][1].reason == "Circuit limit for Garage sent again: Garage is back"
    assert any(isinstance(c, SetChargerLimit) and at == back for at, c in bay.sent)


def test_U9_sent_again_when_a_cable_is_plugged_in() -> None:
    bay = Bay(cfg(), 2000, status=ChargerStatus.DISCONNECTED)
    bay.run(2)
    bay.status = ChargerStatus.CHARGING
    plugged = bay.now
    bay.run(0.5)
    again = [c for at, c in bay.circuit_sent() if at >= plugged]
    assert again[0].reason == "Circuit limit for Garage sent again: cable plugged in at Garage"


def test_U9_sent_again_when_the_charger_loses_its_limit() -> None:
    bay = Bay(cfg(), 2000)
    bay.run(2)
    bay.limit = None
    lost = bay.now
    bay.run(0.5)
    assert any("lost its limit" in c.reason for at, c in bay.circuit_sent() if at >= lost)


def test_C11_a_car_on_one_phase_counts_230_watts_per_ampere() -> None:
    # 4 kWh budget, 1.5 kW house: 6 A on 3 phases (2.4 kW) does not fit, 9 A on 1 phase does.
    bay = Bay(cfg(budget=4.0), 1500, car_phases=1)
    bay.run(2)
    assert bay.limit == 9
    assert not bay.paused
    assert bay.result is not None and bay.result.status.chargers["g"].phases == 1


def test_C11_without_a_reported_current_a_three_phase_charger_counts_398() -> None:
    bay = Bay(cfg(budget=4.0), 1500, car_phases=1, reports_current=False)
    bay.run(6)
    assert bay.paused  # 6 A at 398 W per ampere does not fit; the safe side.


def test_C8_switchable_charger_drops_to_one_phase_before_it_is_paused() -> None:
    bay = Bay(cfg(SWITCH, budget=5.0), 3000)
    bay.run(2)
    assert bay.circuit_phases == 1
    assert not bay.paused
    switch = [c for _, c in bay.circuit_sent() if c.currents_a == (16, 0, 0)]
    assert switch[0].reason.startswith("Garage switched to 1 phase: 6 A on 3 phases does not fit")


def test_C8_paused_when_even_one_phase_does_not_fit() -> None:
    bay = Bay(cfg(SWITCH, budget=5.0), 4000)
    bay.run(6)
    assert bay.paused


def test_C9_back_to_three_phases_after_five_minutes_of_room() -> None:
    bay = Bay(cfg(SWITCH, budget=5.0), 3000)
    bay.run(11)  # On 1 phase, and the 10 minute gap has passed.
    assert bay.circuit_phases == 1
    bay.house_w = 1000
    room_from = bay.now
    bay.run(4.5)
    assert bay.circuit_phases == 1
    bay.run(1)
    assert bay.circuit_phases == 3
    up = [
        (at, c) for at, c in bay.circuit_sent() if c.currents_a == (16, 16, 16) and at > room_from
    ]
    assert up[0][0] - room_from >= timedelta(minutes=5)
    assert up[0][1].reason == "Garage back to 3 phases: room for 6 A on 3 phases for 5 min"


def test_C9_reduces_the_charger_before_going_back_to_three_phases() -> None:
    bay = Bay(cfg(SWITCH, budget=5.0), 3000)
    bay.run(11)
    bay.house_w = 1000
    bay.run(6)
    at_switch = next(
        at
        for at, c in bay.circuit_sent()
        if c.currents_a == (16, 16, 16) and at > T0 + timedelta(minutes=11)
    )
    same_step = [c for at, c in bay.sent if at == at_switch]
    assert isinstance(same_step[-1], SetCircuitLimit)  # After the charger limit.


def test_C10_at_most_one_phase_change_in_ten_minutes() -> None:
    bay = Bay(cfg(SWITCH, budget=5.0), 3000)
    bay.run(1)
    assert bay.circuit_phases == 1
    bay.house_w = 1000
    bay.run(8)  # Room for 3 phases, but the last change was less than 10 minutes ago.
    assert bay.circuit_phases == 1
    bay.run(3)
    assert bay.circuit_phases == 3


def test_N3_circuit_state_survives_a_restart() -> None:
    bay = Bay(cfg(SWITCH, budget=5.0), 3000)
    bay.run(1)
    back = ControlState.from_dict(json.loads(json.dumps(bay.state.to_dict())))
    assert back.circuits == bay.state.circuits
    assert back.chargers == bay.state.chargers


def test_U8_a_short_time_to_live_is_renewed_at_two_thirds_of_it() -> None:
    bay = Bay(cfg(circuit_ttl=timedelta(minutes=3)), 2000, limit=16)
    bay.run(7)
    times = [at - T0 for at, _ in bay.circuit_sent()]
    assert times == [timedelta(0), timedelta(minutes=2), timedelta(minutes=4), timedelta(minutes=6)]


def test_U6_U8_N9_a_short_window_shortens_the_safety_net_in_step() -> None:
    """The level 4 tests use a 2 minute window: a time to live minute lasts 2 s there."""
    config = ControlConfig(BudgetConfig(10.0, window=timedelta(minutes=2)), (GARAGE,))
    assert config.ttl_minute == timedelta(seconds=2)
    assert cfg().ttl_minute == timedelta(minutes=1)  # Every real home.
    bay = Bay(config, 2000, limit=16)
    bay.run(1.5)
    sent = bay.circuit_sent()
    assert [c.ttl_minutes for _, c in sent] == [15] * len(sent)  # Still 15 to the charger.
    times = [at - T0 for at, _ in sent]
    assert times[:4] == [timedelta(seconds=s) for s in (0, 20, 40, 60)]  # 10 of 15 "minutes".


def test_N4_a_circuit_is_named_after_its_chargers_in_the_log() -> None:
    def named(*names: str) -> str:
        chargers = tuple(ChargerConfig(n.lower(), n, circuit_id="522981") for n in names)
        config = ControlConfig(
            BudgetConfig(10.0), chargers, circuits=(CircuitConfig("522981", 20),)
        )
        return circuits(config)[0].name

    assert named("Garage") == "Garage"
    assert named("Høyre", "Venstre") == "Høyre and Venstre"  # Not "522981".
    assert named("A", "B", "C") == "A, B and C"
