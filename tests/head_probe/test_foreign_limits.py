"""Limit changes by others: every dynamic limit change the probe did not make."""

from __future__ import annotations

import importlib
import types
from typing import Any

from tests.head_probe.test_phase_switch import PKG
from tests.head_probe.test_resume_order import (  # noqa: F401  (mods is a fixture)
    T0,
    PlugTimeline,
    _iso,
    _samples,
    _windows_probe,
    mods,
)


def _foreign(mods: Any) -> Any:  # noqa: F811
    return importlib.import_module(f"{PKG}.foreign")


def test_every_change_is_kept_and_a_probe_call_is_told_apart(mods: Any) -> None:  # noqa: F811
    foreign = _foreign(mods)
    limits = foreign.ForeignLimits(PlugTimeline())
    limits.replay(_samples())
    probe = _windows_probe(mods, [{"at": _iso(T0 + 60), "charger": "Venstre", "style": "x"}])
    calls, tests = foreign.probe_calls(probe), mods.plugin.probe_send_windows(probe)
    details = limits.details(calls, tests)
    hoyre = details["per_charger"]["Høyre"]
    assert [(c["from_a"], c["to_a"], c["by"]) for c in hoyre] == [
        (32.0, 4.0, "other"),
        (4.0, 20.0, "other"),
        (20.0, 10.0, "other"),  # after the plug-in summary's 5 minutes, still kept here
    ]
    assert hoyre[0]["since_plug_in_s"] == 5
    assert hoyre[0]["smart_charging"] == "on"
    assert hoyre[0]["status"] == "awaiting_start"
    venstre = details["per_charger"]["Venstre"]
    assert venstre[-1]["by"] == "probe"
    assert venstre[-1]["since_probe_call_s"] == 1.0
    assert details["counts"]["Venstre"] == {"probe": 1, "during probe test": 0, "other": 2}
    answer = limits.answer(calls, tests)
    assert answer.startswith("Høyre: 3 not by the probe; ")
    assert "| Venstre: 2 not by the probe" in answer


def test_a_change_50_s_after_a_resume_is_during_the_test_not_the_probes(
    mods: Any,  # noqa: F811
) -> None:
    # Seen on the real home: 20 A reported 50 s after the resume order test's resume.
    foreign = _foreign(mods)
    limits = foreign.ForeignLimits(PlugTimeline())
    limits.replay(
        [
            [T0 - 10, "probe", "start"],
            [T0 - 10, "hoyre_status", "charging"],
            [T0 - 10, "hoyre_dynamic_charger_limit", "20"],
            [T0 + 1, "hoyre_dynamic_charger_limit", "0"],
            [T0 + 46, "hoyre_dynamic_charger_limit", "8"],
            [T0 + 46, "hoyre_dynamic_charger_limit", "32"],
            [T0 + 95, "hoyre_dynamic_charger_limit", "20"],
        ]
    )
    record = {
        "started": _iso(T0 - 20),
        "ended": _iso(T0 + 140),
        "charger": "Høyre",
        "calls": [
            {"name": "pause", "sent_at": _iso(T0)},
            {"name": "resume", "sent_at": _iso(T0 + 45)},
            {"name": "X", "sent_at": _iso(T0 + 45)},
        ],
    }
    probe = _windows_probe(mods, [])
    probe.resume = types.SimpleNamespace(record=None, tests=[record])
    calls, tests = foreign.probe_calls(probe), mods.plugin.probe_send_windows(probe)
    views = limits.details(calls, tests)["per_charger"]["Høyre"]
    assert [(v["to_a"], v["by"]) for v in views] == [
        (0.0, "probe"),
        (8.0, "probe"),
        (32.0, "probe"),
        (20.0, "during probe test"),
    ]
    assert views[-1]["since_probe_call_s"] == 50.0
    assert views[-1]["last_probe_call"] == "resume order test: X"
    assert "(during test, 50.0 s after a probe call)" in limits.answer(calls, tests)


def test_values_first_seen_after_a_restart_are_no_change(mods: Any) -> None:  # noqa: F811
    foreign = _foreign(mods)
    limits = foreign.ForeignLimits(PlugTimeline())
    limits.replay(
        [
            [T0, "probe", "start"],
            [T0, "hoyre_dynamic_charger_limit", "20"],
            [T0 + 100, "probe", "start"],
            [T0 + 100, "hoyre_dynamic_charger_limit", "16"],
        ]
    )
    assert limits.labels() == []
    assert limits.answer([], []) == "No dynamic limit change seen yet"
