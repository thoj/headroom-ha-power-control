"""E1, E2: the config entry's settings become the core's ControlConfig."""

from __future__ import annotations

from datetime import time, timedelta

import pytest

from custom_components.headroom.config import (
    Item,
    control_config,
    next_number,
    parse_tariff_steps,
)
from custom_components.headroom.core import ControlMode, PhaseMode

SETTINGS = {"power_entity": "sensor.p", "hour_budget_kwh": 5.0}


def test_E1_a_meter_and_an_hour_budget_are_enough() -> None:
    config = control_config(SETTINGS, [])
    assert config.budget.hour_budget_kwh == 5.0
    assert config.budget.safety_margin_kwh == 0.3
    assert config.budget.window == timedelta(hours=1)
    assert config.budget.dynamic is False
    assert config.budget.tariff_steps_kwh == (2, 5, 10, 15, 20, 25)
    assert config.safety_net is True
    assert config.offline_limit_a is None


def test_N9_B5_the_window_dynamic_mode_and_ceiling_come_from_the_options() -> None:
    config = control_config(
        SETTINGS
        | {"window_minutes": 2, "budget_mode": "dynamic", "ceiling_kwh": 10, "offline_limit_a": 8},
        [],
    )
    assert config.budget.window == timedelta(minutes=2)
    assert config.budget.dynamic is True
    assert config.budget.ceiling_kwh == 10.0
    assert config.offline_limit_a == 8


def test_E2_items_become_chargers_cars_loads_and_thermostats() -> None:
    items = [
        Item(
            "c1",
            "charger",
            "Garage",
            {
                "name": "Garage",
                "phase_mode": "switchable",
                "voltage": "400",
                "min_current_a": 7.0,
                "max_current_a": 20.0,
                "priority": 2.0,
                "control_mode": "limits_only",
                "car": "car1",
            },
        ),
        Item(
            "car1",
            "car",
            "Tesla",
            {
                "name": "Tesla",
                "capacity_kwh": 75,
                "efficiency_pct": 85,
                "ready_by": "06:30:00",
                "not_before": "22:00",
            },
        ),
        Item("l1", "load", "Heater", {"name": "Heater", "rated_power_w": 2000, "min_off_min": 10}),
        Item(
            "t1",
            "thermostat",
            "Living",
            {"name": "Living", "rated_power_w": 1500, "setback_c": 17, "shed_order": 2},
        ),
    ]
    config = control_config(SETTINGS, items)
    (charger,) = config.chargers
    assert charger.phase_mode is PhaseMode.SWITCHABLE
    assert charger.control_mode is ControlMode.LIMITS_ONLY
    assert (charger.voltage, charger.min_current_a, charger.max_current_a) == (400, 7, 20)
    assert charger.car_id == "car1"
    (car,) = config.cars
    assert car.efficiency == pytest.approx(0.85)
    assert car.ready_by == time(6, 30)
    assert car.not_before == time(22, 0)
    assert config.loads[0].min_off == timedelta(minutes=10)
    assert config.thermostats[0].setback_c == 17.0


def test_E2_no_linked_car_is_none() -> None:
    config = control_config(SETTINGS, [Item("c1", "charger", "G", {"name": "G", "car": "none"})])
    assert config.chargers[0].car_id is None


def test_E2_tariff_steps_are_read_from_text_and_checked() -> None:
    assert parse_tariff_steps("2; 5,10 ") == (2.0, 5.0, 10.0)
    with pytest.raises(ValueError, match="numbers separated by commas"):
        parse_tariff_steps("2, five")
    with pytest.raises(ValueError, match="rising"):
        control_config(SETTINGS | {"tariff_steps_kwh": "5, 2"}, [])


def test_E2_a_new_item_goes_after_the_others() -> None:
    items = [
        Item("l1", "load", "A", {"shed_order": 3}),
        Item("t1", "thermostat", "B", {"shed_order": 1}),
        Item("c1", "charger", "C", {"priority": 1}),
    ]
    assert next_number(items, ("load", "thermostat"), "shed_order") == 4
    assert next_number(items, ("charger",), "priority") == 2
    assert next_number([], ("charger",), "priority") == 1
