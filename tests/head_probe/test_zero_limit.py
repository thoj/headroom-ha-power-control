"""Smoke tests for the head_probe 0 A limit test and the charger dynamic limit guard.

Uses the same Home Assistant stubs as test_phase_switch.py (Home Assistant is not installed in
the dev environment). Run with:

    PYTHONPATH=/home/tj/Workspace/HA/headroom-ha-power-control:. .venv/bin/pytest tests/head_probe
"""

from __future__ import annotations

import asyncio
import importlib
import sys
import types
from collections.abc import Iterator
from typing import Any

import pytest

from tests.head_probe.test_phase_switch import (
    PKG,
    FakeServices,
    FakeState,
    FakeTimeline,
    _stub_modules,
)

LIMIT = "16"


@pytest.fixture
def mods(monkeypatch: pytest.MonkeyPatch) -> Iterator[types.SimpleNamespace]:
    """Load easee.py, zero.py and the other tests against the stubs; undo afterwards."""
    for name in [n for n in sys.modules if n == "homeassistant" or n.startswith(PKG)]:
        monkeypatch.delitem(sys.modules, name)
    stubs = _stub_modules()
    event = types.ModuleType("homeassistant.helpers.event")
    event.async_track_state_change_event = lambda hass, ids, action: lambda: None
    stubs["homeassistant.helpers.event"] = event
    for name, module in stubs.items():
        monkeypatch.setitem(sys.modules, name, module)
    names = ("easee", "zero", "phase", "pause", "circuit")
    loaded = {n: importlib.import_module(f"{PKG}.{n}") for n in names}
    notes = stubs["homeassistant.components.persistent_notification"].notes
    zero = loaded["zero"]
    for name, value in (
        ("ZERO_BASELINE_S", 0.05),
        ("ZERO_WATCH_S", 0.1),
        ("ZERO_RESTORE_WATCH_S", 0.1),
        ("ZERO_POLL_S", 0.01),
        ("RETRY_PAUSE_S", 0.01),
        ("SETTLE_S", 0.05),
    ):
        monkeypatch.setattr(zero, name, value)
    yield types.SimpleNamespace(**loaded, notes=notes)
    for name in [n for n in sys.modules if n.startswith(f"{PKG}.")]:
        del sys.modules[name]


class SlowServices(FakeServices):
    """Calls whose index is in hang never return (a timed-out call)."""

    def __init__(self, fail: set[int] | None = None, hang: set[int] | None = None) -> None:
        super().__init__(fail)
        self.hang = hang or set()

    async def async_call(
        self, domain: str, service: str, data: dict[str, Any], blocking: bool, target: Any
    ) -> None:
        if len(self.calls) in self.hang:
            self.calls.append((domain, service, dict(data), target))
            await asyncio.sleep(30)
        await super().async_call(domain, service, data, blocking, target)


class Hass:
    def __init__(self, services: FakeServices) -> None:
        self.services = services
        self.data: dict[str, Any] = {}
        self.states: dict[str, FakeState] = {"switch.hoyre_smart_charging": FakeState("on")}

    def async_create_background_task(self, coro: Any, name: str) -> asyncio.Task[None]:
        return asyncio.get_running_loop().create_task(coro)


class Charger:
    def __init__(self, label: str, states: dict[str, FakeState]) -> None:
        self.key = label
        self.label = label
        self.device_id = f"dev-{label}"
        self.serial = "EHHY2EJK"
        self.states = states
        self.roles = {role: f"sensor.{label}_{role}" for role in states}
        self.entities = [
            {
                "entity_id": f"switch.{label}_smart_charging",
                "translation_key": "smart_charging",
                "role_guess": None,
                "disabled_by": None,
            },
            {"entity_id": f"sensor.{label}_output_limit", "role_guess": "output_limit"},
        ]

    def state(self, hass: Any, role: str) -> FakeState | None:
        return self.states.get(role)

    def number(self, hass: Any, role: str) -> float | None:
        state = self.state(hass, role)
        try:
            return float(state.state) if state else None
        except ValueError:
            return None

    def set(self, **values: str) -> None:
        for role, value in values.items():
            attrs = {"unit_of_measurement": "W"} if role == "power" else {}
            self.states[role] = FakeState(value, attrs)


def _charger(status: str = "charging", power: str = "7000", limit: str = LIMIT) -> Charger:
    return Charger(
        "hoyre",
        {
            "status": FakeState(status, {"circuit_id": 522981}),
            "power": FakeState(power, {"unit_of_measurement": "W"}),
            "current": FakeState("10", {}),
            "dynamic_limit": FakeState(limit, {}),
            "reason_no_current": FakeState("no_current_request", {}),
            "session_energy": FakeState("3.2", {}),
        },
    )


def _probe(services: FakeServices, chargers: list[Charger]) -> types.SimpleNamespace:
    return types.SimpleNamespace(
        hass=Hass(services),
        timeline=FakeTimeline(),
        chargers={c.label: c for c in chargers},
        split=types.SimpleNamespace(running=False),
        pause=types.SimpleNamespace(running=False),
        phase=types.SimpleNamespace(running=False),
        zero=types.SimpleNamespace(running=False),
        resume=types.SimpleNamespace(running=False),
        limit_fields=["current", "device_id", "time_to_live"],
        split_style=lambda: "device_id",
        action_command_options=None,
    )


def _run(test: Any) -> None:
    async def go() -> None:
        await test.async_press()
        if test.task is not None:
            await asyncio.wait_for(test.task, 5)

    asyncio.run(go())


def _follow_limit(services: FakeServices, charger: Charger) -> None:
    """Make the fake charger react to the limit like a car would."""

    def on_call(data: dict[str, Any]) -> None:
        if data["current"] == 0:
            charger.set(status="awaiting_start", power="0", current="0", dynamic_limit="0")
            charger.set(reason_no_current="dynamic_charger_current_too_low")
        else:
            charger.set(status="charging", power="7000", current="10")
            charger.set(dynamic_limit=str(data["current"]), reason_no_current="ok")

    services.on_call = on_call


# ---------------------------------------------------------------------- guard


def test_guard_refuses_charger_limits_below_6_a(mods: Any) -> None:
    easee = mods.easee
    services = FakeServices()
    hass = Hass(services)
    for current in (1, 2, 3, 4, 5, 5.9, 0.5, -1):
        for allow_zero in (False, True):
            with pytest.raises(easee.ForbiddenEaseeCallError):
                asyncio.run(
                    easee.async_call_easee(
                        hass,
                        "set_charger_dynamic_limit",
                        {"device_id": "d", "current": current},
                        allow_zero=allow_zero,
                    )
                )
    for data in ({"device_id": "d", "current": "0"}, {"device_id": "d"}, {"current": True}):
        with pytest.raises(easee.ForbiddenEaseeCallError):
            asyncio.run(
                easee.async_call_easee(hass, "set_charger_dynamic_limit", data, allow_zero=True)
            )
    assert services.calls == []


def test_guard_allows_0_a_only_with_the_flag(mods: Any) -> None:
    easee = mods.easee
    services = FakeServices()
    hass = Hass(services)
    data = {"device_id": "d", "current": 0}
    with pytest.raises(easee.ForbiddenEaseeCallError, match="only from the 0 A limit test"):
        asyncio.run(easee.async_call_easee(hass, "set_charger_dynamic_limit", data))
    assert services.calls == []
    asyncio.run(easee.async_call_easee(hass, "set_charger_dynamic_limit", data, allow_zero=True))
    asyncio.run(
        easee.async_call_easee(
            hass, "set_charger_dynamic_limit", {**data, "current": 0.0}, None, allow_zero=True
        )
    )
    for current in (6, 16, 20.0):  # unchanged: 6 A and up need no flag
        asyncio.run(
            easee.async_call_easee(hass, "set_charger_dynamic_limit", {**data, "current": current})
        )
    assert [c[2]["current"] for c in services.calls] == [0, 0.0, 6, 16, 20.0]
    with pytest.raises(easee.ForbiddenEaseeCallError):  # the flag is for this action only
        asyncio.run(
            easee.async_call_easee(
                hass,
                "set_circuit_dynamic_limit",
                {
                    "device_id": "d",
                    "current_p1": 20,
                    "current_p2": 20,
                    "current_p3": 20,
                    "time_to_live": 0,
                },
                allow_zero=True,
            )
        )
    with pytest.raises(easee.ForbiddenEaseeCallError):
        asyncio.run(
            easee.async_call_easee(
                hass, "set_charger_max_limit", {"device_id": "d", "current": 0}, allow_zero=True
            )
        )
    assert len(services.calls) == 5


# ---------------------------------------------------------------------- runs


def test_normal_run_sends_0_a_then_the_recorded_limit(mods: Any) -> None:
    services = FakeServices()
    charger = _charger()
    probe = _probe(services, [charger])
    _follow_limit(services, charger)
    test = mods.zero.ZeroLimitTest(probe)
    markers: list[Any] = []
    on_call = services.on_call
    services.on_call = lambda data: (markers.append(dict(test.running_info or {})), on_call(data))
    _run(test)
    assert [(c[0], c[1]) for c in services.calls] == [("easee", "set_charger_dynamic_limit")] * 2
    assert [c[2] for c in services.calls] == [
        {"device_id": "dev-hoyre", "current": 0},
        {"device_id": "dev-hoyre", "current": 16},
    ]
    assert all(c[3] is None for c in services.calls)
    assert markers[0]["limit_before_a"] == 16  # saved before the 0 A call
    assert probe.timeline.saves >= 2
    rec = test.tests[-1]
    assert rec["result"] == "done"
    assert rec["restored"] is True
    assert test.running_info is None
    s = rec["summary"]
    assert s["limit_before_a"] == 16.0
    assert s["restored_value_a"] == 16
    assert s["zero_call_accepted"] is True
    assert s["reported_zero_limit"] is True
    assert s["stopped_at_zero"] is True
    assert s["power_zero_after_s"] is not None
    assert s["at_zero"]["statuses"] == ["awaiting_start"]
    assert s["at_zero"]["reasons_no_current"] == ["dynamic_charger_current_too_low"]
    assert s["at_zero"]["dynamic_limits_a"] == [0.0]
    assert s["at_zero"]["smart_charging"] == ["on"]
    assert s["charging_back"] is True
    assert s["charging_back_after_s"] is not None
    assert s["limit_back_at_end"] is True
    assert s["disconnected_seen"] is False
    assert s["session_end_seen"] is False
    assert s["status_sequence"]["zero"][0][1] == "awaiting_start"
    assert s["status_sequence"]["restored"][-1][1] == "charging"
    assert "0 A accepted, reported 0: yes" in test.answer()
    assert "charging again after" in test.answer()


def test_restore_is_sent_when_the_0_a_call_fails(mods: Any) -> None:
    services = FakeServices(fail={0})
    probe = _probe(services, [_charger()])
    test = mods.zero.ZeroLimitTest(probe)
    _run(test)
    assert [c[2]["current"] for c in services.calls] == [0, 16]
    rec = test.tests[-1]
    assert rec["result"].startswith("0 A call failed")
    assert rec["zero_call_accepted"] is False
    assert rec["restored"] is True
    assert test.running_info is None  # marker cleared


def test_restore_is_sent_when_the_0_a_call_times_out(
    mods: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(mods.zero, "ZERO_CALL_TIMEOUT_S", 0.05)
    services = SlowServices(hang={0})
    probe = _probe(services, [_charger()])
    test = mods.zero.ZeroLimitTest(probe)
    _run(test)
    assert [c[2]["current"] for c in services.calls] == [0, 16]
    rec = test.tests[-1]
    assert "TimeoutError" in rec["result"]
    assert rec["restored"] is True
    assert test.running_info is None


def test_failed_restore_keeps_the_marker_and_says_so(mods: Any) -> None:
    services = FakeServices(fail={1, 2})
    charger = _charger()
    probe = _probe(services, [charger])
    _follow_limit(services, charger)
    test = mods.zero.ZeroLimitTest(probe)
    _run(test)
    assert [c[2]["current"] for c in services.calls] == [0, 16, 16]  # one retry
    rec = test.tests[-1]
    assert rec["restored"] is False
    assert test.running_info is not None  # the next start warns
    assert "Putting the limit back failed" in mods.notes[-1]


def test_failed_restore_counts_when_the_charger_kept_its_limit(mods: Any) -> None:
    # easee_hass refuses a value it already holds: a 0 A call that never took effect makes
    # the restore fail, but the charger reports the recorded limit.
    services = FakeServices(fail={1, 2})
    probe = _probe(services, [_charger()])
    test = mods.zero.ZeroLimitTest(probe)
    _run(test)
    rec = test.tests[-1]
    assert rec["restored"] is True
    assert "reports 16.0 A" in rec["restored_how"]
    assert test.running_info is None


def test_second_press_restores_at_once(mods: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(mods.zero, "ZERO_WATCH_S", 30.0)
    services = FakeServices()
    charger = _charger()
    probe = _probe(services, [charger])
    _follow_limit(services, charger)
    test = mods.zero.ZeroLimitTest(probe)

    async def run() -> None:
        await test.async_press()
        while not services.calls:
            await asyncio.sleep(0.01)
        await test.async_press()  # abort
        await asyncio.wait_for(test.task, 5)

    asyncio.run(run())
    assert [c[2]["current"] for c in services.calls] == [0, 16]
    rec = test.tests[-1]
    assert rec["result"] == "aborted: button pressed again"
    assert rec["summary"]["charging_back"] is True  # seen in the last sample
    assert test.running_info is None


def test_unload_restores_at_once(mods: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(mods.zero, "ZERO_WATCH_S", 30.0)
    services = FakeServices()
    charger = _charger()
    probe = _probe(services, [charger])
    services.on_call = lambda data: charger.set(power="0", dynamic_limit=str(data["current"]))
    test = mods.zero.ZeroLimitTest(probe)

    async def run() -> None:
        await test.async_press()
        while not services.calls:
            await asyncio.sleep(0.01)
        await asyncio.wait_for(test.async_stop("unload"), 5)

    asyncio.run(run())
    assert [c[2]["current"] for c in services.calls] == [0, 16]
    rec = test.tests[-1]
    assert rec["result"] == "aborted: unload"
    assert rec["summary"]["charging_back"] is None  # not seen, not watched: unknown
    assert "not watched after the restore" in test.answer()


def test_abort_during_baseline_sends_nothing(mods: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(mods.zero, "ZERO_BASELINE_S", 30.0)
    services = FakeServices()
    probe = _probe(services, [_charger()])
    test = mods.zero.ZeroLimitTest(probe)

    async def run() -> None:
        await test.async_press()
        await asyncio.sleep(0.05)
        await test.async_press()
        await asyncio.wait_for(test.task, 5)

    asyncio.run(run())
    assert services.calls == []
    assert test.tests[-1]["restored"] == "nothing was sent"
    assert "0 A not sent" in test.answer()


def test_stops_before_0_a_when_charging_ended_in_the_baseline(mods: Any) -> None:
    services = FakeServices()
    charger = _charger()
    probe = _probe(services, [charger])
    test = mods.zero.ZeroLimitTest(probe)

    async def run() -> None:
        await test.async_press()
        charger.set(status="completed", power="0")
        await asyncio.wait_for(test.task, 5)

    asyncio.run(run())
    assert services.calls == []
    assert test.tests[-1]["result"].startswith("stopped before 0 A, nothing sent")


# ---------------------------------------------------------------------- refusals


@pytest.mark.parametrize(
    ("other", "why"),
    [
        ("pause", "pause/resume test is running"),
        ("phase", "phase switch test is running"),
        ("split", "circuit split test is running"),
    ],
)
def test_refuses_while_another_test_runs(mods: Any, other: str, why: str) -> None:
    services = FakeServices()
    probe = _probe(services, [_charger()])
    getattr(probe, other).running = True
    test = mods.zero.ZeroLimitTest(probe)
    _run(test)
    assert test.task is None
    assert why in test.answer()
    assert services.calls == []


@pytest.mark.parametrize(
    ("charger", "why"),
    [
        (_charger(status="awaiting_start", power="0"), "is not charging"),
        (_charger(status="charging", power="300"), "is not charging"),  # 0.3 kW <= 0.5 kW
        (_charger(power="unavailable"), "is not charging"),
        (_charger(limit="unavailable"), "dynamic charger limit cannot be read"),
        (_charger(limit="0"), "below 6 A"),
    ],
)
def test_refusals_for_the_charger(mods: Any, charger: Charger, why: str) -> None:
    services = FakeServices()
    probe = _probe(services, [charger])
    test = mods.zero.ZeroLimitTest(probe)
    _run(test)
    assert test.task is None
    assert why in test.answer()
    assert services.calls == []
    assert test.refusals


def test_refuses_without_a_limit_entity_or_the_action(mods: Any) -> None:
    services = FakeServices()
    charger = _charger()
    del charger.roles["dynamic_limit"]
    probe = _probe(services, [charger])
    test = mods.zero.ZeroLimitTest(probe)
    _run(test)
    assert "no enabled dynamic charger limit entity" in test.answer()
    charger.roles["dynamic_limit"] = "sensor.hoyre_dynamic_limit"
    services.has_service = lambda domain, service: False
    _run(test)
    assert "easee.set_charger_dynamic_limit is not available" in test.answer()
    assert services.calls == []


def test_other_tests_refuse_while_this_one_runs(mods: Any) -> None:
    services = FakeServices()
    probe = _probe(services, [_charger()])
    probe.zero.running = True
    probe.circuit_ids = lambda: {"hoyre": 522981}
    probe.circuit_rating = lambda: (20.0, "test")
    probe.circuit_limit_fields = []
    probe.split_pair = lambda: list(probe.chargers.values()) * 2
    for test in (
        mods.phase.PhaseSwitchTest(probe),
        mods.pause.PauseTest(probe),
        mods.circuit.SplitTest(probe),
    ):
        asyncio.run(test.async_press())
        assert test.task is None
        assert "0 A limit test is running" in test.refusals[-1]["why"]
    assert services.calls == []


def test_restart_marker_warns_and_sends_nothing(mods: Any) -> None:
    services = FakeServices()
    probe = _probe(services, [_charger()])
    marker = {"started": "2026-12-14T12:00:00", "charger": "hoyre", "limit_before_a": 16}
    probe.timeline.loaded = {"zero_limit_running": marker, "zero_limit_tests": []}
    test = mods.zero.ZeroLimitTest(probe)
    test.restore()
    assert services.calls == []
    assert test.interrupted == marker
    assert test.running_info is None
    assert "by hand" in mods.notes[-1]
    assert "no time to live" in mods.notes[-1]
    assert test.details()["interrupted_before_last_start"] == marker


def test_keeps_five_tests(mods: Any) -> None:
    services = FakeServices()
    probe = _probe(services, [_charger()])
    old = [{"started": str(i), "result": "done", "summary": {}} for i in range(5)]
    probe.timeline.loaded = {"zero_limit_tests": old}
    test = mods.zero.ZeroLimitTest(probe)
    test.restore()
    _run(test)
    assert len(test.tests) == 5
    details = test.details()
    assert details["last"]["result"] == "done"
    assert [e["started"] for e in details["earlier"]] == ["1", "2", "3", "4"]
    assert set(details["earlier"][0]) == {"started", "charger", "result", "restored", "summary"}
