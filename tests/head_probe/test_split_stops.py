"""The split test rides through a car's short stop and aborts only after a long one."""

from __future__ import annotations

import types
from collections import Counter
from collections.abc import Iterator
from typing import Any

import pytest

from tests.head_probe.test_zero_limit import mods  # noqa: F401  (fixture)

from .test_phase_switch import FakeState


class FakeCharger:
    def __init__(self, label: str) -> None:
        self.label = label
        self.status = "charging"

    def state(self, hass: Any, role: str) -> FakeState:
        return FakeState(self.status)


@pytest.fixture
def split(mods: types.SimpleNamespace) -> Iterator[tuple[Any, Any]]:  # noqa: F811
    circuit = mods.circuit
    test = circuit.SplitTest.__new__(circuit.SplitTest)
    test.probe = types.SimpleNamespace(hass=None)
    yield circuit, test


def test_a_short_stop_is_recorded_and_the_step_goes_on(split: tuple[Any, Any]) -> None:
    circuit, test = split
    a, b = FakeCharger("Høyre"), FakeCharger("Venstre")
    unusable: Counter[str] = Counter()
    stopped: Counter[str] = Counter()
    stops: list[dict[str, Any]] = []
    poll = circuit.SPLIT_POLL_S
    a.status = "awaiting_start"  # Høyre's car stopped for about 6 s (probe 0.0.6).
    assert test._still_charging((a, b), unusable, stopped, stops, 1 * poll) is None
    assert test._still_charging((a, b), unusable, stopped, stops, 2 * poll) is None
    a.status = "charging"
    assert test._still_charging((a, b), unusable, stopped, stops, 3 * poll) is None
    assert stops == [{"charger": "Høyre", "at_s": round(1 * poll), "lasted_s": round(2 * poll)}]


def test_a_long_stop_aborts(split: tuple[Any, Any]) -> None:
    circuit, test = split
    a, b = FakeCharger("Høyre"), FakeCharger("Venstre")
    unusable: Counter[str] = Counter()
    stopped: Counter[str] = Counter()
    a.status = "awaiting_start"
    polls = round(circuit.SPLIT_STOP_ABORT_S / circuit.SPLIT_POLL_S)
    reasons = [test._still_charging((a, b), unusable, stopped, [], 0.0) for _ in range(polls)]
    assert reasons[:-1] == [None] * (polls - 1)
    assert reasons[-1] == "Høyre stopped charging for 60 s (status awaiting_start)"


def test_a_status_change_alone_no_longer_aborts(split: tuple[Any, Any]) -> None:
    _circuit, test = split
    a = FakeCharger("Høyre")
    reasons: list[str] = []
    test.pair = (a, FakeCharger("Venstre"))
    test.task = types.SimpleNamespace(done=lambda: False)
    test.abort = reasons.append
    test.on_status(a, FakeState("awaiting_start"))
    assert reasons == []
