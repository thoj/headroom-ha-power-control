"""Smoke tests for the head_probe resume order test and the plug-in limits summary.

Uses the same Home Assistant stubs as test_phase_switch.py (Home Assistant is not installed in
the dev environment). Run with:

    PYTHONPATH=/home/tj/Workspace/HA/headroom-ha-power-control:. .venv/bin/pytest tests/head_probe
"""

from __future__ import annotations

import asyncio
import importlib
import sys
import time
import types
from collections import deque
from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any

import pytest

from tests.head_probe.test_phase_switch import (
    PKG,
    FakeServices,
    FakeState,
    FakeTimeline,
    _stub_modules,
)
from tests.head_probe.test_zero_limit import Charger, Hass, _run

PAUSE = ("easee", "action_command", {"device_id": "dev-hoyre", "action_command": "pause"}, None)
RESUME = ("easee", "action_command", {"device_id": "dev-hoyre", "action_command": "resume"}, None)


def _limit(current: int) -> tuple[str, str, dict[str, Any], None]:
    return (
        "easee",
        "set_charger_dynamic_limit",
        {"device_id": "dev-hoyre", "current": current},
        None,
    )


@pytest.fixture
def mods(monkeypatch: pytest.MonkeyPatch) -> Iterator[types.SimpleNamespace]:
    """Load resume.py, plugin.py and the other tests against the stubs; undo afterwards."""
    for name in [n for n in sys.modules if n == "homeassistant" or n.startswith(PKG)]:
        monkeypatch.delitem(sys.modules, name)
    stubs = _stub_modules()
    listeners: list[tuple[set[str], Any]] = []

    def track(hass: Any, ids: list[str], action: Any) -> Any:
        item = (set(ids), action)
        listeners.append(item)
        return lambda: listeners.remove(item)

    event = types.ModuleType("homeassistant.helpers.event")
    event.async_track_state_change_event = track
    stubs["homeassistant.helpers.event"] = event
    for name, module in stubs.items():
        monkeypatch.setitem(sys.modules, name, module)
    names = ("easee", "zero", "phase", "pause", "circuit", "resume", "plugin")
    loaded = {n: importlib.import_module(f"{PKG}.{n}") for n in names}
    resume = loaded["resume"]
    for name, value in (
        ("RESUME_ORDER_BASELINE_S", 0.05),
        ("RESUME_ORDER_PAUSE_WATCH_S", 0.1),
        ("RESUME_ORDER_WATCH_S", 0.2),
        ("RESUME_ORDER_POLL_S", 0.01),
        ("RESUME_ORDER_SETTLE_S", 0.2),
        ("RETRY_PAUSE_S", 0.01),
        ("SETTLE_POLL_S", 0.01),
    ):
        monkeypatch.setattr(resume, name, value)
    notes = stubs["homeassistant.components.persistent_notification"].notes
    yield types.SimpleNamespace(**loaded, notes=notes, listeners=listeners)
    for name in [n for n in sys.modules if n.startswith(f"{PKG}.")]:
        del sys.modules[name]


class LiveCharger(Charger):
    """A fake charger whose changes reach the test's state change listener."""

    listeners: list[tuple[set[str], Any]]

    def set(self, **values: str) -> None:
        super().set(**values)
        for role in values:
            entity_id = self.roles.get(role)
            for ids, action in list(getattr(self, "listeners", [])):
                if entity_id in ids:
                    action(
                        types.SimpleNamespace(
                            data={"entity_id": entity_id, "new_state": self.states[role]},
                            time_fired_timestamp=time.time(),
                        )
                    )


def _charger(
    mods: Any, status: str = "charging", power: str = "7000", limit: str = "16"
) -> LiveCharger:
    charger = LiveCharger(
        "hoyre",
        {
            "status": FakeState(status, {"circuit_id": 522981}),
            "power": FakeState(power, {"unit_of_measurement": "W"}),
            "current": FakeState("10", {}),
            "dynamic_limit": FakeState(limit, {}),
            "output_limit": FakeState("16", {}),
            "reason_no_current": FakeState("no_current_request", {}),
        },
    )
    charger.listeners = mods.listeners
    return charger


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
        action_command_options=["start", "stop", "pause", "resume"],
    )


def _easee(services: FakeServices, charger: LiveCharger, *, resume_32: str = "later") -> None:
    """Make the fake charger act like the real one: pause sets 0 A, resume sets 32 A (at once
    or a little later), a limit call sets the limit and lets the car charge."""

    def on_call(data: dict[str, Any]) -> None:
        command = data.get("action_command")
        if command == "pause":
            charger.set(status="awaiting_start", power="0", current="0", dynamic_limit="0")
            charger.set(reason_no_current="max_dynamic_charger_current_too_low")
        elif command == "resume":
            if resume_32 == "now":
                charger.set(dynamic_limit="32")
            else:
                asyncio.get_running_loop().call_later(0.03, lambda: charger.set(dynamic_limit="32"))
        else:
            charger.set(status="charging", power="7000", current="10", reason_no_current="ok")
            charger.set(dynamic_limit=str(data["current"]))

    services.on_call = on_call


# ---------------------------------------------------------------------- runs


def test_normal_run_sends_pause_resume_x_then_l0(mods: Any) -> None:
    services = FakeServices()
    charger = _charger(mods)
    probe = _probe(services, [charger])
    _easee(services, charger)
    test = mods.resume.ResumeOrderTest(probe)
    markers: list[Any] = []
    seen_between: list[int] = []
    on_call = services.on_call

    def watch(data: dict[str, Any]) -> None:
        markers.append(dict(test.running_info or {}))
        if data.get("action_command") == "resume":
            # Runs at the first loop turn after resume returns: X must already be out.
            asyncio.get_running_loop().call_soon(lambda: seen_between.append(len(services.calls)))
        on_call(data)

    services.on_call = watch
    _run(test)
    assert services.calls == [PAUSE, RESUME, _limit(8), _limit(16)]
    assert seen_between == [3]  # pause, resume, X: no await in between resume and X
    assert markers[0]["limit_before_a"] == 16  # saved before the pause call
    assert markers[0]["x_a"] == 8
    rec = test.tests[-1]
    assert rec["result"] == "done"
    assert rec["restored"] is True
    assert rec["restore"]["resumed_first"] is False
    assert test.running_info is None
    x_call = next(c for c in rec["calls"] if c["name"] == "X")
    assert x_call["ms_from_resume_call"] < 50
    assert x_call["returned_ms_from_resume_call"] >= x_call["ms_from_resume_call"]
    s = rec["summary"]
    assert s["limit_before_a"] == 16.0
    assert s["x_a"] == 8
    assert s["restored_value_a"] == 16
    assert s["x_sent_ms_after_resume_call"] == x_call["ms_from_resume_call"]
    values = [v for _t, v in s["limit_after_resume_sequence"]]
    assert values == [0.0, 8.0, 32.0]  # X landed, then Easee's 32 A won
    assert s["final_limit_a"] == 32.0
    assert s["x_survived"] is False
    assert s["x_seen"] is True
    assert s["saw_32"] is True
    assert s["saw_32_after_s"] is not None
    assert s["charging_back"] is True
    assert s["status_sequence"]["paused"][0][1] == "awaiting_start"
    assert s["status_sequence"]["after_resume"][-1][1] == "charging"
    assert s["limit_back_at_end"] is True
    answer = test.answer()
    assert "X survived: NO" in answer
    assert "back to 16 A ok" in answer


def test_x_survives_when_32_comes_first(mods: Any) -> None:
    services = FakeServices()
    charger = _charger(mods)
    probe = _probe(services, [charger])
    _easee(services, charger, resume_32="now")
    test = mods.resume.ResumeOrderTest(probe)
    _run(test)
    assert services.calls == [PAUSE, RESUME, _limit(8), _limit(16)]
    s = test.tests[-1]["summary"]
    assert [v for _t, v in s["limit_after_resume_sequence"]] == [0.0, 32.0, 8.0]
    assert s["final_limit_a"] == 8.0
    assert s["x_survived"] is True
    assert s["x_settled_after_s"] is not None
    assert s["saw_32"] is True
    assert "X survived: yes" in test.answer()


def test_x_is_7_a_when_the_limit_is_8_a(mods: Any) -> None:
    services = FakeServices()
    charger = _charger(mods, limit="8")
    probe = _probe(services, [charger])
    _easee(services, charger)
    test = mods.resume.ResumeOrderTest(probe)
    _run(test)
    assert services.calls == [PAUSE, RESUME, _limit(7), _limit(8)]
    assert mods.resume.pick_x(20.0) == 8
    assert mods.resume.pick_x(8.0) == 7


def test_failed_resume_is_resumed_again_then_l0(mods: Any) -> None:
    services = FakeServices(fail={1})
    charger = _charger(mods)
    probe = _probe(services, [charger])
    _easee(services, charger)
    test = mods.resume.ResumeOrderTest(probe)
    _run(test)
    assert services.calls == [PAUSE, RESUME, RESUME, _limit(16)]  # no X
    rec = test.tests[-1]
    assert rec["result"].startswith("resume call failed")
    assert rec["resume_ok"] is False
    assert rec["restore"]["resumed_first"] is True
    assert rec["restore"]["resume_ok"] is True
    assert rec["restore"]["limit_changed_after_s"] is not None  # waited for 32 A to show
    assert rec["restored"] is True
    assert test.running_info is None
    assert "resume FAILED" in test.answer()


def test_restore_retries_once_each_and_keeps_the_marker(mods: Any) -> None:
    services = FakeServices(fail={1, 2, 3, 4, 5})  # every resume and both limits fail
    charger = _charger(mods)
    probe = _probe(services, [charger])
    _easee(services, charger)
    test = mods.resume.ResumeOrderTest(probe)
    _run(test)
    assert services.calls == [PAUSE, RESUME, RESUME, RESUME, _limit(16), _limit(16)]
    rec = test.tests[-1]
    assert rec["restored"] is False
    assert test.running_info is not None  # the next start warns
    assert "Putting hoyre back failed" in mods.notes[-1]


def test_failed_pause_is_resumed_then_l0(mods: Any) -> None:
    services = FakeServices(fail={0})
    charger = _charger(mods)
    probe = _probe(services, [charger])
    _easee(services, charger)
    test = mods.resume.ResumeOrderTest(probe)
    _run(test)
    assert services.calls == [PAUSE, RESUME, _limit(16)]
    rec = test.tests[-1]
    assert rec["result"].startswith("pause call failed")
    assert rec["restored"] is True


def test_second_press_during_the_pause_resumes_then_l0(
    mods: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(mods.resume, "RESUME_ORDER_PAUSE_WATCH_S", 30.0)
    services = FakeServices()
    charger = _charger(mods)
    probe = _probe(services, [charger])
    _easee(services, charger)
    test = mods.resume.ResumeOrderTest(probe)

    async def run() -> None:
        await test.async_press()
        while not services.calls:
            await asyncio.sleep(0.01)
        await test.async_press()  # abort
        await asyncio.wait_for(test.task, 5)

    asyncio.run(run())
    assert services.calls == [PAUSE, RESUME, _limit(16)]
    rec = test.tests[-1]
    assert rec["result"] == "aborted: button pressed again"
    assert rec["restore"]["resumed_first"] is True
    assert rec["restored"] is True
    assert test.running_info is None


def test_unload_after_resume_sends_only_l0(mods: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(mods.resume, "RESUME_ORDER_WATCH_S", 30.0)
    services = FakeServices()
    charger = _charger(mods)
    probe = _probe(services, [charger])
    _easee(services, charger)
    test = mods.resume.ResumeOrderTest(probe)

    async def run() -> None:
        await test.async_press()
        while len(services.calls) < 3:
            await asyncio.sleep(0.01)
        await asyncio.wait_for(test.async_stop("unload"), 5)

    asyncio.run(run())
    assert services.calls == [PAUSE, RESUME, _limit(8), _limit(16)]
    rec = test.tests[-1]
    assert rec["result"] == "aborted: unload"
    assert rec["summary"]["x_survived"] is None  # not watched in full: unknown
    assert rec["restored"] is True


def test_abort_during_baseline_sends_nothing(mods: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(mods.resume, "RESUME_ORDER_BASELINE_S", 30.0)
    services = FakeServices()
    probe = _probe(services, [_charger(mods)])
    test = mods.resume.ResumeOrderTest(probe)

    async def run() -> None:
        await test.async_press()
        await asyncio.sleep(0.05)
        await test.async_press()
        await asyncio.wait_for(test.task, 5)

    asyncio.run(run())
    assert services.calls == []
    assert test.tests[-1]["restored"] == "nothing was sent"
    assert test.running_info is None
    assert "pause not sent" in test.answer()


# ---------------------------------------------------------------------- refusals


@pytest.mark.parametrize(
    ("other", "why"),
    [
        ("pause", "pause/resume test is running"),
        ("phase", "phase switch test is running"),
        ("split", "circuit split test is running"),
        ("zero", "0 A limit test is running"),
    ],
)
def test_refuses_while_another_test_runs(mods: Any, other: str, why: str) -> None:
    services = FakeServices()
    probe = _probe(services, [_charger(mods)])
    getattr(probe, other).running = True
    test = mods.resume.ResumeOrderTest(probe)
    _run(test)
    assert test.task is None
    assert why in test.answer()
    assert why in mods.notes[-1]
    assert services.calls == []


@pytest.mark.parametrize(
    ("kwargs", "why"),
    [
        ({"status": "awaiting_start", "power": "0"}, "is not charging"),
        ({"status": "charging", "power": "300"}, "is not charging"),
        ({"power": "unavailable"}, "is not charging"),
        ({"limit": "unavailable"}, "dynamic charger limit cannot be read"),
        ({"limit": "4"}, "below 6 A"),
        ({"limit": "0"}, "below 6 A"),
    ],
)
def test_refusals_for_the_charger(mods: Any, kwargs: dict[str, str], why: str) -> None:
    services = FakeServices()
    probe = _probe(services, [_charger(mods, **kwargs)])
    test = mods.resume.ResumeOrderTest(probe)
    _run(test)
    assert test.task is None
    assert why in test.answer()
    assert test.refusals
    assert services.calls == []


def test_refuses_without_the_actions_or_pause_and_resume(mods: Any) -> None:
    services = FakeServices()
    probe = _probe(services, [_charger(mods)])
    probe.action_command_options = ["start", "stop"]
    test = mods.resume.ResumeOrderTest(probe)
    _run(test)
    assert "does not list pause and resume" in test.answer()
    services.has_service = lambda domain, service: service != "action_command"
    _run(test)
    assert "easee.action_command is not available" in test.answer()
    del probe.chargers["hoyre"].roles["dynamic_limit"]
    services.has_service = lambda domain, service: True
    probe.action_command_options = None
    _run(test)
    assert "no enabled dynamic charger limit entity" in test.answer()
    assert services.calls == []


def test_other_tests_refuse_while_this_one_runs(mods: Any) -> None:
    services = FakeServices()
    probe = _probe(services, [_charger(mods)])
    probe.resume.running = True
    probe.circuit_ids = lambda: {"hoyre": 522981}
    probe.circuit_rating = lambda: (20.0, "test")
    probe.circuit_limit_fields = []
    probe.split_pair = lambda: list(probe.chargers.values()) * 2
    for test in (
        mods.phase.PhaseSwitchTest(probe),
        mods.pause.PauseTest(probe),
        mods.circuit.SplitTest(probe),
        mods.zero.ZeroLimitTest(probe),
    ):
        asyncio.run(test.async_press())
        assert test.task is None
        assert "resume order test is running" in test.refusals[-1]["why"]
    assert services.calls == []


def test_restart_marker_warns_and_sends_nothing(mods: Any) -> None:
    services = FakeServices()
    probe = _probe(services, [_charger(mods)])
    marker = {"started": "2026-12-14T12:00:00", "charger": "hoyre", "limit_before_a": 16, "x_a": 8}
    probe.timeline.loaded = {"resume_order_running": marker, "resume_order_tests": []}
    test = mods.resume.ResumeOrderTest(probe)
    test.restore()
    assert services.calls == []
    assert test.interrupted == marker
    assert test.running_info is None
    assert "resumed" in mods.notes[-1]
    assert "back to 16 A by hand" in mods.notes[-1]
    assert test.details()["interrupted_before_last_start"] == marker


def test_keeps_five_tests_the_last_in_full(mods: Any) -> None:
    services = FakeServices()
    charger = _charger(mods)
    probe = _probe(services, [charger])
    _easee(services, charger)
    old = [{"started": str(i), "result": "done", "summary": {}, "timeline": [1]} for i in range(5)]
    probe.timeline.loaded = {"resume_order_tests": old}
    test = mods.resume.ResumeOrderTest(probe)
    test.restore()
    _run(test)
    assert len(test.tests) == 5
    assert probe.timeline.providers["resume_order_tests"]() is test.tests
    assert all("timeline" not in t for t in test.tests[:-1])  # earlier ones as summaries
    details = test.details()
    assert details["last"]["result"] == "done"
    assert details["last"]["timeline"]
    assert [e["started"] for e in details["earlier"]] == ["1", "2", "3", "4"]


# ---------------------------------------------------------------------- plug-in limits

T0 = datetime(2026, 12, 13, 17, 32, tzinfo=UTC).timestamp()  # in the past: running tests end now


class PlugTimeline:
    def __init__(self) -> None:
        self.entities: dict[str, dict[str, Any]] = {}
        for label, prefix in (("Høyre", "hoyre"), ("Venstre", "venstre")):
            for role, key in (
                ("status", "status"),
                ("dynamic_limit", "dynamic_charger_limit"),
                ("reason_no_current", "reason_for_no_current"),
                ("power", "power"),
            ):
                self.entities[f"{prefix}_{key}"] = {
                    "entity_id": f"sensor.{prefix}_{key}",
                    "charger": label,
                    "role": role,
                }
        self.entities["hoyre_smart_charging"] = {
            "entity_id": "switch.hoyre_smart_charging",
            "charger": "Høyre",
            "role": "smart_charging",
        }
        self.entities["ams_p"] = {"entity_id": "sensor.ams_p", "charger": None, "role": "meter"}


def _samples() -> list[list[Any]]:
    """Both cars plugged in at 17:32. A few seconds later something sets 4 A (charging stops,
    max_dynamic_charger_current_too_low), 12 s after that 20 A on both, then charging starts.
    At 60 s the probe's number sends 16 A to Venstre."""
    s: list[list[Any]] = [
        [T0 - 600, "probe", "start"],
        [T0 - 600, "hoyre_status", "disconnected"],
        [T0 - 600, "hoyre_dynamic_charger_limit", "32"],
        [T0 - 600, "hoyre_reason_for_no_current", "no_current_request"],
        [T0 - 600, "hoyre_smart_charging", "on"],
        [T0 - 600, "venstre_status", "disconnected"],
        [T0 - 600, "venstre_dynamic_charger_limit", "32.0"],
        [T0, "hoyre_status", "awaiting_start"],
        [T0 + 1, "venstre_status", "awaiting_start"],
        [T0 + 2, "ams_p", "1200"],
        [T0 + 5, "hoyre_dynamic_charger_limit", "4"],
        [T0 + 5, "hoyre_reason_for_no_current", "max_dynamic_charger_current_too_low"],
        [T0 + 6, "venstre_dynamic_charger_limit", "4.0"],
        [T0 + 9, "hoyre_dynamic_charger_limit", "unavailable"],  # flap: no change
        [T0 + 10, "hoyre_dynamic_charger_limit", "4"],
        [T0 + 17, "hoyre_dynamic_charger_limit", "20"],
        [T0 + 17, "venstre_dynamic_charger_limit", "20"],
        [T0 + 21, "hoyre_status", "charging"],
        [T0 + 21, "hoyre_reason_for_no_current", "ok"],
        [T0 + 23, "venstre_status", "charging"],
        [T0 + 61, "venstre_dynamic_charger_limit", "16"],
        [T0 + 301, "hoyre_dynamic_charger_limit", "10"],  # after the 5 minutes
    ]
    return s


def _windows_probe(mods: Any, calls: list[dict[str, Any]]) -> types.SimpleNamespace:
    def idle(tests: list[dict[str, Any]] | None = None) -> types.SimpleNamespace:
        return types.SimpleNamespace(record=None, tests=tests or [])

    return types.SimpleNamespace(
        calls=deque(calls),
        timeline=types.SimpleNamespace(split_tests=[]),
        split=idle(),
        pause=idle(),
        phase=idle(),
        zero=idle(),
        resume=idle(),
    )


def _iso(t: float) -> str:
    return datetime.fromtimestamp(t, UTC).isoformat()


def test_plugin_limits_from_a_hand_made_timeline(mods: Any) -> None:
    plugins = mods.plugin.PluginLimits(PlugTimeline())
    plugins.replay(_samples())
    probe = _windows_probe(mods, [{"at": _iso(T0 + 60), "charger": "Venstre", "style": "x"}])
    windows = mods.plugin.probe_send_windows(probe)
    answer = plugins.answer(windows)
    assert answer == (
        "Høyre 17:32: 32 > 4 @5 s (other) > 20 @17 s (other); charging @21 s | "
        "Venstre 17:32: 32 > 4 @5 s (other) > 20 @16 s (other) > 16 @60 s (probe); "
        "charging @22 s"
    )
    details = plugins.details(windows)
    hoyre = details["per_charger"]["Høyre"][-1]
    assert hoyre["smart_charging_at_plug_in"] == "on"
    assert hoyre["limit_at_plug_in_a"] == 32.0
    assert hoyre["window_open"] is False
    assert hoyre["closed"] == "window over"
    first = hoyre["changes"][0]
    assert first["after_s"] == 5.0
    assert first["from_a"] == 32.0
    assert first["to_a"] == 4.0
    assert first["status"] == "awaiting_start"
    assert first["by"] == "other"
    assert hoyre["changes"][1]["reason_no_current"] == "max_dynamic_charger_current_too_low"
    assert len(hoyre["changes"]) == 2  # unavailable flap and the change after 5 min left out
    venstre = details["per_charger"]["Venstre"][-1]
    assert venstre["smart_charging_at_plug_in"] == "no switch recorded"
    assert venstre["changes"][-1]["by"] == "probe"
    assert venstre["changes"][-1]["probe_sends"] == ["limit call"]
    assert venstre["changes"][-1]["status"] == "charging"


def test_plugin_limits_tests_count_as_probe_and_restarts_close(mods: Any) -> None:
    plugins = mods.plugin.PluginLimits(PlugTimeline())
    samples = [s for s in _samples() if s[0] <= T0 + 20]
    plugins.replay(samples)
    probe = _windows_probe(mods, [])
    probe.zero = types.SimpleNamespace(
        record=None,
        tests=[{"started": _iso(T0 + 15), "ended": _iso(T0 + 16), "charger": "Høyre"}],
    )
    probe.phase = types.SimpleNamespace(
        record={"started": _iso(T0 + 3), "chargers": ["Venstre"]}, tests=[]
    )
    windows = mods.plugin.probe_send_windows(probe)
    answer = plugins.answer(windows)
    assert "Høyre 17:32: 32 > 4 @5 s (other) > 20 @17 s (probe); not charging yet" in answer
    assert "Venstre 17:32: 32 > 4 @5 s (probe) > 20 @16 s (probe)" in answer
    plugins.feed([T0 + 30, "probe", "start"])
    plugins.feed([T0 + 31, "hoyre_status", "awaiting_start"])  # after a restart: no plug-in
    hoyre = plugins.details(windows)["per_charger"]["Høyre"]
    assert len(hoyre) == 1
    assert hoyre[0]["closed"] == "probe restarted"
    assert "not charging yet; no" not in plugins.answer(windows)
    assert "Høyre 17:32: 32 > 4 @5 s (other) > 20 @17 s (probe); no charging (probe restarted)" in (
        plugins.answer(windows)
    )


def test_plugin_limits_keeps_ten_per_charger_and_unplug_closes(mods: Any) -> None:
    plugins = mods.plugin.PluginLimits(PlugTimeline())
    plugins.feed([T0, "hoyre_status", "disconnected"])
    for i in range(12):
        t = T0 + 1000 * (i + 1)
        plugins.feed([t, "hoyre_status", "awaiting_start"])
        plugins.feed([t + 2, "hoyre_dynamic_charger_limit", str(6 + i)])
        plugins.feed([t + 50, "hoyre_status", "disconnected"])
    rows = plugins.details([])["per_charger"]["Høyre"]
    assert len(rows) == 10
    assert rows[-1]["unplugged_after_s"] == 50.0
    assert rows[-1]["closed"] == "unplugged"
    assert rows[-1]["changes"][0]["to_a"] == 17.0
    assert mods.plugin.PluginLimits(PlugTimeline()).answer([]).startswith("No plug-in seen")
