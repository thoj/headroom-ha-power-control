"""The replay reader: Home Assistant's history CSV drives the house load (Simulation.md)."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest

from simulator.replay import ReplayHouse, read_history
from simulator.scenario import ReplaySpec

CSV = """entity_id,state,last_changed
sensor.import,3000,2026-01-15T17:00:00.000Z
sensor.import,unavailable,2026-01-15T17:05:00.000Z
sensor.import,5000,2026-01-15T17:10:00.000Z
sensor.charger,1000,2026-01-15T17:00:00.000Z
sensor.charger,0,2026-01-15T17:08:00.000Z
"""


def at(hh: int, mm: int) -> datetime:
    return datetime(2026, 1, 15, hh, mm, tzinfo=UTC)


@pytest.fixture
def history_file(tmp_path: Path) -> Path:
    path = tmp_path / "history.csv"
    path.write_text(CSV, encoding="utf-8")
    return path


def test_each_value_holds_until_the_next_and_unavailable_keeps_the_last(
    history_file: Path,
) -> None:
    series = read_history(history_file)["sensor.import"]
    assert series.at(at(17, 0)) == 3000
    assert series.at(at(17, 7)) == 3000  # unavailable at 17:05 is skipped
    assert series.at(at(17, 10)) == 5000
    assert series.at(at(16, 59)) == 0.0


def test_house_load_is_import_less_the_simulated_entities(history_file: Path) -> None:
    house = ReplayHouse.from_spec(ReplaySpec(history_file, "sensor.import", ("sensor.charger",)))
    assert house.power_w(at(17, 2)) == 2000
    assert house.power_w(at(17, 9)) == 3000
    assert house.span == (at(17, 0), at(17, 10))


def test_values_in_kilowatts_are_scaled(tmp_path: Path) -> None:
    path = tmp_path / "kw.csv"
    path.write_text("entity_id,state,last_changed\nsensor.import,2.5,2026-01-15T17:00:00Z\n")
    house = ReplayHouse.from_spec(ReplaySpec(path, "sensor.import", unit="kW"))
    assert house.power_w(at(17, 30)) == 2500


def test_a_missing_entity_is_refused(history_file: Path) -> None:
    with pytest.raises(ValueError, match=r"sensor\.oven"):
        ReplayHouse.from_spec(ReplaySpec(history_file, "sensor.import", ("sensor.oven",)))
