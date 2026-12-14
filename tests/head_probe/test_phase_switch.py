"""Smoke tests for the head_probe phase switch test and its Easee guard.

Home Assistant is not installed in the dev environment, so the few Home Assistant names the
probe modules use are stubbed in sys.modules, and the probe package is loaded without its
__init__.py. Run with:

    PYTHONPATH=/home/tj/Workspace/HA/headroom-ha-power-control:. .venv/bin/pytest tests/head_probe
"""

from __future__ import annotations

import asyncio
import importlib
import sys
import types
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

PROBE_DIR = Path(__file__).resolve().parents[2] / "probe" / "custom_components" / "head_probe"
PKG = "custom_components.head_probe"


class HomeAssistantError(Exception):
    """Stand-in for homeassistant.exceptions.HomeAssistantError."""


class FakeState:
    def __init__(self, state: str, attributes: dict[str, Any] | None = None) -> None:
        self.state = state
        self.attributes = attributes or {}


def _stub_modules() -> dict[str, types.ModuleType]:
    def mod(name: str, **attrs: Any) -> types.ModuleType:
        m = types.ModuleType(name)
        m.__dict__.update(attrs)
        return m

    dt = mod(
        "homeassistant.util.dt",
        now=lambda: datetime.now(UTC),
        utcnow=lambda: datetime.now(UTC),
        as_local=lambda d: d,
        utc_from_timestamp=lambda t: datetime.fromtimestamp(t, UTC),
    )
    notes: list[str] = []
    stubs = {
        "homeassistant": mod("homeassistant"),
        "homeassistant.core": mod(
            "homeassistant.core",
            HomeAssistant=object,
            State=FakeState,
            Event=object,
            EventStateChangedData=dict,
            callback=lambda f: f,
        ),
        "homeassistant.exceptions": mod(
            "homeassistant.exceptions", HomeAssistantError=HomeAssistantError
        ),
        "homeassistant.const": mod(
            "homeassistant.const", STATE_UNAVAILABLE="unavailable", STATE_UNKNOWN="unknown"
        ),
        "homeassistant.helpers": mod("homeassistant.helpers"),
        "homeassistant.helpers.device_registry": mod(
            "homeassistant.helpers.device_registry", DeviceEntry=object
        ),
        "homeassistant.helpers.entity_registry": mod(
            "homeassistant.helpers.entity_registry", RegistryEntry=object
        ),
        "homeassistant.helpers.storage": mod("homeassistant.helpers.storage", Store=object),
        "homeassistant.components": mod("homeassistant.components"),
        "homeassistant.components.persistent_notification": mod(
            "homeassistant.components.persistent_notification",
            async_create=lambda hass, message, **kw: notes.append(message),
            notes=notes,
        ),
        "homeassistant.util": mod("homeassistant.util", dt=dt),
        "homeassistant.util.dt": dt,
    }
    for name in (
        "homeassistant",
        "homeassistant.helpers",
        "homeassistant.components",
        "homeassistant.util",
    ):
        stubs[name].__path__ = []  # packages
    stubs["homeassistant.components"].persistent_notification = stubs[
        "homeassistant.components.persistent_notification"
    ]
    pkg = types.ModuleType(PKG)
    pkg.__path__ = [str(PROBE_DIR)]  # skip __init__.py, which needs all of Home Assistant
    stubs[PKG] = pkg
    return stubs


@pytest.fixture
def probe_modules(monkeypatch: pytest.MonkeyPatch) -> Iterator[types.SimpleNamespace]:
    """Load easee.py and phase.py against the stubs; undo everything afterwards."""
    for name in [n for n in sys.modules if n == "homeassistant" or n.startswith(PKG)]:
        monkeypatch.delitem(sys.modules, name)
    for name, module in _stub_modules().items():
        monkeypatch.setitem(sys.modules, name, module)
    easee = importlib.import_module(f"{PKG}.easee")
    phase = importlib.import_module(f"{PKG}.phase")
    yield types.SimpleNamespace(easee=easee, phase=phase)
    for name in [n for n in sys.modules if n.startswith(f"{PKG}.")]:
        del sys.modules[name]


class FakeServices:
    def __init__(self, fail: set[int] | None = None) -> None:
        self.calls: list[tuple[str, str, dict[str, Any], Any]] = []
        self.fail = fail or set()  # indexes of calls that raise
        self.on_call: Any = None

    def has_service(self, domain: str, service: str) -> bool:
        return True

    async def async_call(
        self, domain: str, service: str, data: dict[str, Any], blocking: bool, target: Any
    ) -> None:
        index = len(self.calls)
        self.calls.append((domain, service, dict(data), target))
        if index in self.fail:
            raise HomeAssistantError(f"call {index} failed")
        if self.on_call:
            self.on_call(data)


class FakeHass:
    def __init__(self, services: FakeServices) -> None:
        self.services = services
        self.data: dict[str, Any] = {}

    def async_create_background_task(self, coro: Any, name: str) -> asyncio.Task[None]:
        return asyncio.get_running_loop().create_task(coro)


class FakeCharger:
    def __init__(self, label: str, device_id: str, states: dict[str, FakeState]) -> None:
        self.key = label
        self.label = label
        self.device_id = device_id
        self.states = states
        self.roles = {role: f"sensor.{label}_{role}" for role in states}
        self.entities = [
            {"entity_id": f"sensor.{label}_current", "role_guess": "current", "disabled_by": "x"}
        ]

    def state(self, hass: Any, role: str) -> FakeState | None:
        return self.states.get(role)

    def number(self, hass: Any, role: str) -> float | None:
        state = self.state(hass, role)
        try:
            return float(state.state) if state else None
        except ValueError:
            return None


class FakeTimeline:
    def __init__(self) -> None:
        self.providers: dict[str, Any] = {}
        self.loaded: dict[str, Any] = {}
        self.saves = 0

    async def async_save(self) -> None:
        self.saves += 1

    def schedule_save(self) -> None:
        self.saves += 1


def _charger(label: str, status: str, power_w: float, current: float) -> FakeCharger:
    attrs = {"circuit_id": 522981, "circuit_ratedCurrent": 20.0, "state_outputPhase": 30}
    return FakeCharger(
        label,
        f"dev-{label}",
        {
            "status": FakeState(status, attrs),
            "power": FakeState(str(power_w), {"unit_of_measurement": "W"}),
            "current": FakeState(str(current), {}),
            "dynamic_limit": FakeState("20", {}),
        },
    )


def _probe(services: FakeServices, chargers: list[FakeCharger]) -> types.SimpleNamespace:
    probe = types.SimpleNamespace(
        hass=FakeHass(services),
        timeline=FakeTimeline(),
        chargers={c.label: c for c in chargers},
        split=types.SimpleNamespace(running=False),
        pause=types.SimpleNamespace(running=False),
        zero=types.SimpleNamespace(running=False),
        resume=types.SimpleNamespace(running=False),
        circuit_limit_fields=["current_p1", "current_p2", "current_p3", "device_id"],
    )
    probe.circuit_ids = lambda: {
        c.label: c.states["status"].attributes["circuit_id"] for c in chargers
    }
    probe.circuit_rating = lambda: (20.0, "status circuit_ratedCurrent")
    return probe


def _fast(monkeypatch: pytest.MonkeyPatch, phase: types.ModuleType) -> None:
    for name, value in (
        ("PHASE_BASELINE_S", 0.05),
        ("PHASE_SWITCH_WATCH_S", 0.1),
        ("PHASE_RESTORE_WATCH_S", 0.1),
        ("PHASE_POLL_S", 0.01),
    ):
        monkeypatch.setattr(phase, name, value)


# ---------------------------------------------------------------------- guard


@pytest.mark.parametrize(
    "service",
    [
        "set_charger_max_limit",
        "set_circuit_max_limit",
        "set_charger_phase_mode",
        "set_circuit_offline_limit",
        "reboot",
    ],
)
def test_guard_refuses_forbidden_services(probe_modules: Any, service: str) -> None:
    easee = probe_modules.easee
    services = FakeServices()
    data = {"device_id": "d", "current_p1": 20, "current_p2": 20, "current_p3": 20}
    with pytest.raises(easee.ForbiddenEaseeCallError):
        asyncio.run(easee.async_call_easee(FakeHass(services), service, data))
    assert services.calls == []


def test_guard_allows_only_the_two_circuit_shapes(probe_modules: Any) -> None:
    easee = probe_modules.easee
    services = FakeServices()
    hass = FakeHass(services)
    switch = {"device_id": "d", "current_p1": 20, "current_p2": 0, "current_p3": 0}
    restore = {"device_id": "d", "current_p1": 20, "current_p2": 20, "current_p3": 20}
    for data in ({**switch, "time_to_live": 5}, {**restore, "time_to_live": 0}):
        asyncio.run(easee.async_call_easee(hass, "set_circuit_dynamic_limit", data))
    assert len(services.calls) == 2
    refused = [
        {**switch, "time_to_live": 0},  # a phase cut that never expires
        {**switch, "time_to_live": 6},  # longer than 5 minutes
        {**switch},  # no time to live
        {**switch, "current_p1": 5, "time_to_live": 5},  # phase 1 below 6 A
        {**restore, "current_p1": 0, "current_p2": 0, "current_p3": 0, "time_to_live": 0},
        {**restore, "current_p3": 41, "time_to_live": 5},  # above 40 A
        {**restore, "time_to_live": 0, "charger_id": "EH1"},  # two targets
        {"current_p1": 20, "current_p2": 20, "current_p3": 20, "time_to_live": 0},  # none
        {**restore, "time_to_live": 0, "current": 10},  # unknown field
        {**restore, "current_p1": 20.0, "time_to_live": 0},  # not a whole number
        {"device_id": "d", "current_p1": 20, "time_to_live": 0},  # phases left out
    ]
    for data in refused:
        with pytest.raises(easee.ForbiddenEaseeCallError):
            asyncio.run(easee.async_call_easee(hass, "set_circuit_dynamic_limit", data))
    with pytest.raises(easee.ForbiddenEaseeCallError):  # circuit named as a target
        asyncio.run(
            easee.async_call_easee(
                hass,
                "set_circuit_dynamic_limit",
                {**restore, "time_to_live": 0},
                {"device_id": "d"},
            )
        )
    assert len(services.calls) == 2


# ---------------------------------------------------------------------- phase switch test


def test_restore_is_sent_when_the_switch_call_fails(
    probe_modules: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    phase = probe_modules.phase
    _fast(monkeypatch, phase)
    services = FakeServices(fail={0})
    probe = _probe(
        services,
        [_charger("hoyre", "charging", 13800, 20), _charger("venstre", "disconnected", 0, 0)],
    )
    test = phase.PhaseSwitchTest(probe)

    async def run() -> None:
        await test.async_press()
        assert test.task is not None
        await test.task

    asyncio.run(run())
    sent = [c[2] for c in services.calls]
    assert [c[1] for c in services.calls] == ["set_circuit_dynamic_limit"] * 2
    assert sent[0] == {
        "device_id": "dev-hoyre",
        "current_p1": 20,
        "current_p2": 0,
        "current_p3": 0,
        "time_to_live": 5,
    }
    assert sent[1] == {
        "device_id": "dev-hoyre",
        "current_p1": 20,
        "current_p2": 20,
        "current_p3": 20,
        "time_to_live": 0,
    }
    rec = test.tests[-1]
    assert rec["result"].startswith("switch call failed")
    assert rec["restored"] is True
    assert rec["errors"] and "call 0 failed" in rec["errors"][0]
    assert test.running_info is None


def test_full_run_records_phases_both_ways(
    probe_modules: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    phase = probe_modules.phase
    _fast(monkeypatch, phase)
    services = FakeServices()
    hoyre = _charger("hoyre", "charging", 13800, 20)  # 13800 / (20 x 230) = 3 phases
    venstre = _charger("venstre", "awaiting_start", 0, 0)
    probe = _probe(services, [hoyre, venstre])

    def on_call(data: dict[str, Any]) -> None:
        one_phase = data["current_p2"] == 0
        hoyre.states["power"] = FakeState(
            "4600" if one_phase else "13800", {"unit_of_measurement": "W"}
        )

    services.on_call = on_call
    test = phase.PhaseSwitchTest(probe)

    async def run() -> None:
        await test.async_press()
        await test.task

    asyncio.run(run())
    rec = test.tests[-1]
    assert rec["result"] == "done"
    assert len(services.calls) == 2
    s = rec["summary"]["hoyre"]
    assert s["phases_before"]["estimate"] == 3
    assert s["phases_during"]["estimate"] == 1
    assert s["phases_after"]["estimate"] == 3
    assert s["kept_charging_through_switch"] is True
    assert s["resumed"] is True
    assert rec["summary"]["venstre"]["charging_before"] is False
    assert rec["before"]["hoyre"]["missing_or_disabled"]["output_limit"] is None
    assert "hoyre: 3>1>3 ph, kept charging" in test.answer()


def test_refuses_without_a_connected_car_or_with_another_test(probe_modules: Any) -> None:
    phase = probe_modules.phase
    services = FakeServices()
    probe = _probe(services, [_charger("hoyre", "disconnected", 0, 0)])
    test = phase.PhaseSwitchTest(probe)
    asyncio.run(test.async_press())
    assert test.task is None
    assert "no charger on the circuit has a car connected" in test.answer()
    probe.chargers["hoyre"].states["status"].state = "charging"
    probe.pause.running = True
    asyncio.run(test.async_press())
    assert test.task is None
    assert "pause/resume test is running" in test.answer()
    assert services.calls == []


def test_phase_estimates(probe_modules: Any) -> None:
    phase = probe_modules.phase
    assert phase.estimate_phases(13800, 20) == 3
    assert phase.estimate_phases(4600, 20) == 1
    assert phase.estimate_phases(None, 20) is None
    assert phase.estimate_phases(50, 0.2) is None
    assert phase.phases_from_output_phase(30) == 3
    assert phase.phases_from_output_phase("10") == 1
    assert phase.phases_from_output_phase(0) is None
    assert phase.phases_from_output_phase("P1_T2_T3_TN") == 1


def test_second_press_restores_at_once(probe_modules: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    phase = probe_modules.phase
    _fast(monkeypatch, phase)
    monkeypatch.setattr(phase, "PHASE_SWITCH_WATCH_S", 30.0)
    services = FakeServices()
    probe = _probe(services, [_charger("hoyre", "charging", 13800, 20)])
    test = phase.PhaseSwitchTest(probe)

    async def run() -> None:
        await test.async_press()
        while not services.calls:
            await asyncio.sleep(0.01)
        await test.async_press()  # abort
        await asyncio.wait_for(test.task, 5)

    asyncio.run(run())
    assert [c[2]["current_p2"] for c in services.calls] == [0, 20]
    assert services.calls[1][2]["time_to_live"] == 0
    assert test.tests[-1]["result"] == "aborted: button pressed again"
    assert test.running_info is None
