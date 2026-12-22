"""Level 3: the entities Headroom creates, and the settings they change (E4, K8, C18, N4)."""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Any

import pytest
from freezegun.api import FrozenDateTimeFactory
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry, async_fire_time_changed

from custom_components.headroom.diagnostics import async_get_config_entry_diagnostics

from .conftest import add_easee_charger, charger_data, headroom_entry, subentry

Calls = list[tuple[str, dict[str, Any]]]


def _at(hour: int, minute: int) -> datetime:
    return datetime(2026, 1, 15, hour, minute, tzinfo=dt_util.get_default_time_zone())


async def _home(
    hass: HomeAssistant,
    meter: dict[str, str],
    freezer: FrozenDateTimeFactory,
    before_setup: Callable[[MockConfigEntry], None] | None = None,
    **options: Any,
) -> MockConfigEntry:
    """The garage charger with a car, a heater and a thermostat; 17:30, over budget."""
    freezer.move_to(_at(17, 30))
    hass.states.async_set("sensor.ams_p", "12000", {"unit_of_measurement": "W"})
    hass.states.async_set("switch.heater", "on")
    hass.states.async_set("climate.living", "heat", {"temperature": 21, "hvac_action": "heating"})
    device_id = add_easee_charger(hass, "Garage", "EH000001", power_kw=6.4, limit_a=16)
    entry = headroom_entry(
        hass,
        meter,
        [
            subentry("car", "Tesla", {"name": "Tesla", "capacity_kwh": 75}),
            subentry(
                "load",
                "Heater",
                {"name": "Heater", "entity_id": "switch.heater", "rated_power_w": 2000},
            ),
            subentry(
                "thermostat",
                "Living",
                {"name": "Living", "entity_id": "climate.living", "rated_power_w": 1500},
            ),
        ],
        **options,
    )
    car = next(iter(entry.subentries))
    hass.config_entries.async_add_subentry(
        entry, _sub("charger", "Garage", charger_data(device_id, car=car))
    )
    if before_setup is not None:
        before_setup(entry)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


def _sub(kind: str, title: str, data: dict[str, Any]) -> Any:
    from homeassistant.config_entries import ConfigSubentry

    return ConfigSubentry(data=data, subentry_type=kind, title=title, unique_id=None)


def _ids(entry: MockConfigEntry) -> dict[str, str]:
    return {s.title: sid for sid, s in entry.subentries.items()}


def _entity(hass: HomeAssistant, entry: MockConfigEntry, platform: str, item: str, key: str) -> str:
    unique_id = f"{entry.entry_id}_{item or 'home'}_{key}"
    entity_id = er.async_get(hass).async_get_entity_id(platform, "headroom", unique_id)
    assert entity_id, unique_id
    return entity_id


def _state(hass: HomeAssistant, entity_id: str) -> str:
    state = hass.states.get(entity_id)
    assert state is not None
    return state.state


async def test_E_the_entities_for_home_charger_car_load_and_thermostat_exist(
    hass: HomeAssistant, meter: dict[str, str], easee_calls: Calls, freezer: FrozenDateTimeFactory
) -> None:
    entry = await _home(hass, meter, freezer)
    ids = _ids(entry)
    expected = {
        ("sensor", ""): [
            "status",
            "energy_this_hour",
            "projected_hour_use",
            "effective_hour_budget",
            "headroom",
            "tariff_step",
            "month_average",
            "month_peak_1",
            "month_peak_2",
            "month_peak_3",
            "last_action",
        ],
        ("switch", ""): ["master"],
        ("number", ""): ["hour_budget"],
        ("select", ""): ["budget_mode"],
        ("sensor", ids["Garage"]): ["charger_state", "allocated_current", "phases"],
        ("switch", ids["Garage"]): ["charge_now", "excluded"],
        ("number", ids["Garage"]): ["priority"],
        ("sensor", ids["Tesla"]): [
            "state_of_charge",
            "soc_source",
            "energy_needed",
            "deadline",
        ],
        ("number", ids["Tesla"]): ["target_charge", "assumed_state_of_charge"],
        ("time", ids["Tesla"]): ["ready_by"],
        ("binary_sensor", ids["Heater"]): ["shed"],
        ("binary_sensor", ids["Living"]): ["turned_down"],
        ("sensor", ids["Living"]): ["restore_target"],
    }
    for (platform, item), keys in expected.items():
        for key in keys:
            _entity(hass, entry, platform, item, key)
    projected = float(_state(hass, _entity(hass, entry, "sensor", "", "projected_hour_use")))
    assert projected == pytest.approx(6.0)
    # The heater and the thermostat are shed before the charger is slowed (the core's order).
    assert (
        int(_state(hass, _entity(hass, entry, "sensor", ids["Garage"], "allocated_current"))) <= 16
    )
    assert _state(hass, _entity(hass, entry, "sensor", "", "status")) == "shedding"  # D4
    assert _state(hass, _entity(hass, entry, "binary_sensor", ids["Heater"], "shed")) == "on"
    living = _entity(hass, entry, "sensor", ids["Living"], "restore_target")
    assert float(_state(hass, living)) == 21.0
    assert _state(hass, _entity(hass, entry, "sensor", ids["Tesla"], "soc_source")) == "assumed"


async def test_N4_the_last_action_shows_its_reason_and_the_log(
    hass: HomeAssistant, meter: dict[str, str], easee_calls: Calls, freezer: FrozenDateTimeFactory
) -> None:
    entry = await _home(hass, meter, freezer)
    state = hass.states.get(_entity(hass, entry, "sensor", "", "last_action"))
    assert state is not None
    assert "Garage" in state.state
    assert state.attributes["log"][0]["reason"]
    assert state.attributes["log"][0]["sent"] is True


async def test_D3_S11_hour_end_and_finish_are_attributes_and_the_old_sensors_are_removed(
    hass: HomeAssistant, meter: dict[str, str], easee_calls: Calls, freezer: FrozenDateTimeFactory
) -> None:
    registry = er.async_get(hass)
    old: list[str] = []

    def old_sensors(entry: MockConfigEntry) -> None:
        tesla = _ids(entry)["Tesla"]
        for item, key in (("home", "hour_ends"), (tesla, "finish_time")):
            unique_id = f"{entry.entry_id}_{item}_{key}"
            registry.async_get_or_create("sensor", "headroom", unique_id, config_entry=entry)
            old.append(unique_id)

    entry = await _home(hass, meter, freezer, before_setup=old_sensors)
    # Timestamp sensors of their own put an entry in Activity at every change.
    for unique_id in old:
        assert registry.async_get_entity_id("sensor", "headroom", unique_id) is None, unique_id
    state = hass.states.get(_entity(hass, entry, "sensor", "", "energy_this_hour"))
    assert state is not None
    assert datetime.fromisoformat(state.attributes["hour_ends"]) == _at(18, 0)
    needed = hass.states.get(_entity(hass, entry, "sensor", _ids(entry)["Tesla"], "energy_needed"))
    assert needed is not None
    assert float(needed.state) > 0
    assert datetime.fromisoformat(needed.attributes["finish"]) > _at(17, 30)


async def test_E4_changing_the_hour_budget_entity_changes_the_control(
    hass: HomeAssistant, meter: dict[str, str], easee_calls: Calls, freezer: FrozenDateTimeFactory
) -> None:
    entry = await _home(hass, meter, freezer)
    budget = _entity(hass, entry, "number", "", "hour_budget")
    assert float(_state(hass, budget)) == 5.0
    await hass.services.async_call(
        "number", "set_value", {"entity_id": budget, "value": 8.0}, blocking=True
    )
    await hass.async_block_till_done()
    runtime = entry.runtime_data
    assert runtime.config.budget.hour_budget_kwh == 8.0
    assert float(_state(hass, budget)) == 8.0
    assert float(_state(hass, _entity(hass, entry, "sensor", "", "effective_hour_budget"))) == 8.0


async def test_E4_a_setting_that_does_not_fit_is_refused_with_the_cores_words(
    hass: HomeAssistant, meter: dict[str, str], easee_calls: Calls, freezer: FrozenDateTimeFactory
) -> None:
    entry = await _home(hass, meter, freezer, ceiling_kwh=6.0)
    budget = _entity(hass, entry, "number", "", "hour_budget")
    with pytest.raises(HomeAssistantError, match="ceiling cannot be below"):
        await hass.services.async_call(
            "number", "set_value", {"entity_id": budget, "value": 8.0}, blocking=True
        )
    assert entry.runtime_data.config.budget.hour_budget_kwh == 5.0


async def test_E4_mode_priority_target_ready_by_and_assumed_charge_are_entities(
    hass: HomeAssistant, meter: dict[str, str], easee_calls: Calls, freezer: FrozenDateTimeFactory
) -> None:
    entry = await _home(hass, meter, freezer)
    ids = _ids(entry)
    calls = [
        (
            "select",
            "select_option",
            _entity(hass, entry, "select", "", "budget_mode"),
            {"option": "dynamic"},
        ),
        (
            "number",
            "set_value",
            _entity(hass, entry, "number", ids["Garage"], "priority"),
            {"value": 2},
        ),
        (
            "number",
            "set_value",
            _entity(hass, entry, "number", ids["Tesla"], "target_charge"),
            {"value": 90},
        ),
        (
            "time",
            "set_value",
            _entity(hass, entry, "time", ids["Tesla"], "ready_by"),
            {"time": "06:15:00"},
        ),
        (
            "number",
            "set_value",
            _entity(hass, entry, "number", ids["Tesla"], "assumed_state_of_charge"),
            {"value": 55},
        ),
    ]
    for domain, service, entity_id, data in calls:
        await hass.services.async_call(
            domain, service, {"entity_id": entity_id} | data, blocking=True
        )
    await hass.async_block_till_done()
    config = entry.runtime_data.config
    assert config.budget.dynamic is True
    assert config.chargers[0].priority == 2
    car = config.cars[0]
    assert car.target_pct == 90
    assert car.ready_by.isoformat() == "06:15:00"
    assert entry.runtime_data.assumed[ids["Tesla"]][0] == 55
    assert _state(hass, calls[3][2]) == "06:15:00"
    assert float(_state(hass, calls[4][2])) == 55


async def test_N3_setting_changes_survive_a_reload_and_a_later_setup_change_wins(
    hass: HomeAssistant, meter: dict[str, str], easee_calls: Calls, freezer: FrozenDateTimeFactory
) -> None:
    entry = await _home(hass, meter, freezer)
    budget = _entity(hass, entry, "number", "", "hour_budget")
    await hass.services.async_call(
        "number", "set_value", {"entity_id": budget, "value": 7.0}, blocking=True
    )
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.runtime_data.config.budget.hour_budget_kwh == 7.0
    hass.config_entries.async_update_entry(entry, options=entry.options | {"hour_budget_kwh": 4.0})
    await hass.async_block_till_done()  # reloads
    assert entry.runtime_data.config.budget.hour_budget_kwh == 4.0


async def test_K8_C18_the_master_switch_and_charge_now(
    hass: HomeAssistant, meter: dict[str, str], easee_calls: Calls, freezer: FrozenDateTimeFactory
) -> None:
    entry = await _home(hass, meter, freezer)
    garage = _ids(entry)["Garage"]
    charge_now = _entity(hass, entry, "switch", garage, "charge_now")
    await hass.services.async_call("switch", "turn_on", {"entity_id": charge_now}, blocking=True)
    assert _state(hass, charge_now) == "on"
    assert entry.runtime_data.state.chargers[garage].charge_now is True
    master = _entity(hass, entry, "switch", "", "master")
    assert _state(hass, master) == "on"
    count = len(easee_calls)
    await hass.services.async_call("switch", "turn_off", {"entity_id": master}, blocking=True)
    await hass.async_block_till_done()
    assert _state(hass, master) == "off"
    assert _state(hass, _entity(hass, entry, "sensor", "", "status")) == "off"
    let_go = easee_calls[count:]
    # K8: the circuit goes to its rating on all three phases with no time to live; the charger
    # already reports its 16 A maximum, so its limit is not sent again (U1).
    assert any(s == "set_circuit_dynamic_limit" and d["time_to_live"] == 0 for s, d in let_go)
    assert entry.runtime_data.state.enabled is False


async def test_D4_dry_run_shows_in_the_status(
    hass: HomeAssistant, meter: dict[str, str], easee_calls: Calls, freezer: FrozenDateTimeFactory
) -> None:
    entry = await _home(hass, meter, freezer, dry_run=True)
    assert _state(hass, _entity(hass, entry, "sensor", "", "status")) == "dry_run"
    assert easee_calls == []


async def test_O12_N4_diagnostics_hold_the_reason_log_and_the_limit_changes_by_others(
    hass: HomeAssistant, meter: dict[str, str], easee_calls: Calls, freezer: FrozenDateTimeFactory
) -> None:
    entry = await _home(hass, meter, freezer)
    data = await async_get_config_entry_diagnostics(hass, entry)
    assert data["reason_log"][0]["reason"]
    assert "last_renewal" in data
    assert data["chargers"]["Garage"]["serial"] == "EH000001"
    assert data["chargers"]["Garage"]["entities_found"]["dynamic_limit"] == (
        "sensor.garage_dynamic_charger_limit"
    )
    assert data["status_word"] == "shedding"
    assert "Garage" in data["limit_changes_by_others"]
    assert data["entities"]["home"]["last_action"] == "sensor.headroom_last_action"
    assert data["entities"]["Garage"]["charger_state"].startswith("sensor.garage")
    import json

    json.dumps(data)  # The download must be JSON.


async def test_O12_D5_the_charger_state_carries_its_car_and_the_latest_changes_by_others(
    hass: HomeAssistant, meter: dict[str, str], easee_calls: Calls, freezer: FrozenDateTimeFactory
) -> None:
    entry = await _home(hass, meter, freezer)
    charger = next(s.subentry_id for s in entry.subentries.values() if s.subentry_type == "charger")
    car = next(s.subentry_id for s in entry.subentries.values() if s.subentry_type == "car")
    state_id = _entity(hass, entry, "sensor", charger, "charger_state")
    car_device = dr.async_get(hass).async_get_device_by_identifier(
        ("headroom", car), entry.entry_id
    )
    assert car_device is not None
    attributes = hass.states.get(state_id).attributes  # type: ignore[union-attr]
    assert attributes["car_device_id"] == car_device.id
    assert attributes["limit_changes_by_others"] == []
    # A minute later something else sets the limit to 11 A.
    freezer.tick(timedelta(seconds=60))
    limit = "sensor.garage_dynamic_charger_limit"
    hass.states.async_set(limit, "11", hass.states.get(limit).attributes)  # type: ignore[union-attr]
    for _ in range(2):
        freezer.tick(timedelta(seconds=10))
        async_fire_time_changed(hass)
        await hass.async_block_till_done()
    (change,) = hass.states.get(state_id).attributes["limit_changes_by_others"]  # type: ignore[union-attr]
    assert change["to_a"] == 11


async def test_E4_each_item_device_hangs_under_the_home_device(
    hass: HomeAssistant, meter: dict[str, str], easee_calls: Calls, freezer: FrozenDateTimeFactory
) -> None:
    entry = await _home(hass, meter, freezer)
    registry = dr.async_get(hass)
    home = registry.async_get_device_by_identifier(("headroom", entry.entry_id), entry.entry_id)
    assert home is not None
    for sub in entry.subentries.values():
        device = registry.async_get_device_by_identifier(
            ("headroom", sub.subentry_id), entry.entry_id
        )
        assert device is not None and device.via_device_id == home.id
        assert (device.config_entry_id, device.config_subentry_id) == (
            entry.entry_id,
            sub.subentry_id,
        )


async def test_D4_over_budget_once_nothing_more_can_be_reduced_and_safe_mode(
    hass: HomeAssistant, meter: dict[str, str], easee_calls: Calls, freezer: FrozenDateTimeFactory
) -> None:
    entry = await _home(hass, meter, freezer)
    runtime = entry.runtime_data
    assert runtime.status is not None and runtime.status.headroom_kwh < 0
    runtime.state.nothing_left_window = runtime.status.window_start
    assert runtime.status_word == "over_budget"
    from dataclasses import replace

    runtime.status = replace(runtime.status, safe_mode=True)
    assert runtime.status_word == "safe_mode"
