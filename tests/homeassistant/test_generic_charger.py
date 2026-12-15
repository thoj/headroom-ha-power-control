"""G1 to G5: a generic charger, set up and controlled through its number and switch."""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

from freezegun.api import FrozenDateTimeFactory
from homeassistant.config_entries import SOURCE_USER, ConfigEntryState
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.headroom.chargers.easee import EaseeCharger
from custom_components.headroom.chargers.generic import GenericCharger
from custom_components.headroom.core import ChargerStatus
from custom_components.headroom.diagnostics import async_get_config_entry_diagnostics

from .conftest import add_easee_charger, charger_data, headroom_entry, selector_config, subentry

Calls = list[tuple[str, str, dict[str, Any]]]

LIMIT = "input_number.wallbox_limit"
SWITCH = "input_boolean.wallbox_charging"
POWER = "sensor.wallbox_power"


def _wallbox(hass: HomeAssistant, limit_a: int = 16, power_kw: float = 6.4, low: int = 0) -> None:
    hass.states.async_set(
        LIMIT, str(limit_a), {"unit_of_measurement": "A", "min": low, "max": 32, "step": 1}
    )
    hass.states.async_set(SWITCH, "on")
    hass.states.async_set(POWER, str(power_kw), {"unit_of_measurement": "kW"})
    hass.states.async_set("input_number.wallbox_kw", "3", {"unit_of_measurement": "kW"})


def _record(hass: HomeAssistant) -> Calls:
    """Stand-in input_number and input_boolean actions that record each call."""
    calls: Calls = []

    async def record(call: ServiceCall) -> None:
        calls.append((call.domain, call.service, dict(call.data)))

    hass.services.async_register("input_number", "set_value", record)
    for service in ("turn_on", "turn_off"):
        hass.services.async_register("input_boolean", service, record)
    return calls


def _generic_data(name: str = "Wallbox", **extra: Any) -> dict[str, Any]:
    return {
        "name": name,
        "charger_type": "generic",
        "limit_entity": LIMIT,
        "power_entity": POWER,
        "charge_switch_entity": SWITCH,
        "zero_stops": True,
        "phase_mode": "three",
        "voltage": "230",
        "min_current_a": 6,
        "max_current_a": 16,
        "priority": 1,
        "car": "none",
        "control_mode": "full",
    } | extra


# ---------------------------------------------------------------- setup


async def _generic_form(hass: HomeAssistant, entry: MockConfigEntry) -> dict[str, Any]:
    result = await hass.config_entries.subentries.async_init(
        (entry.entry_id, "charger"), context={"source": SOURCE_USER}
    )
    return await hass.config_entries.subentries.async_configure(
        result["flow_id"], {"next_step_id": "generic"}
    )


async def test_G1_G2_a_generic_charger_is_added_with_its_number_and_switch(
    hass: HomeAssistant, entry: MockConfigEntry
) -> None:
    _wallbox(hass)
    result = await _generic_form(hass, entry)
    assert result["step_id"] == "generic"
    assert selector_config(result, "phase_mode")["options"] == ["three", "one"]  # G5
    form = {"name": "Wallbox", "limit_entity": LIMIT, "power_entity": POWER}
    wrong = await hass.config_entries.subentries.async_configure(
        result["flow_id"], form | {"limit_entity": "input_number.wallbox_kw"}
    )
    assert wrong["errors"] == {"limit_entity": "bad_current_unit"}
    too_high = await hass.config_entries.subentries.async_configure(
        result["flow_id"], form | {"max_current_a": 32, "voltage": "230"}
    )
    assert too_high["type"] is FlowResultType.CREATE_ENTRY  # 32 A is the number's maximum.
    (charger,) = [s for s in entry.subentries.values() if s.subentry_type == "charger"]
    assert charger.data["charger_type"] == "generic"
    assert charger.data["zero_stops"] is True  # The number goes down to 0 A (G4).
    assert "charge_switch_entity" not in charger.data

    again = await _generic_form(hass, entry)
    again = await hass.config_entries.subentries.async_configure(
        again["flow_id"], form | {"name": "Wallbox 2"}
    )
    assert again["errors"] == {"limit_entity": "already_added"}


async def test_G2_a_minimum_below_the_numbers_range_is_refused_and_reconfigure_keeps_the_type(
    hass: HomeAssistant, entry: MockConfigEntry
) -> None:
    _wallbox(hass, low=8)
    result = await _generic_form(hass, entry)
    form = {"name": "Wallbox", "limit_entity": LIMIT, "power_entity": POWER}
    low = await hass.config_entries.subentries.async_configure(result["flow_id"], form)
    assert low["errors"] == {"min_current_a": "below_entity_min"}
    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"], form | {"min_current_a": 8, "charge_switch_entity": SWITCH}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    sid = next(iter(entry.subentries))
    assert entry.subentries[sid].data["zero_stops"] is False
    result = await entry.start_subentry_reconfigure_flow(hass, sid)
    assert result["step_id"] == "reconfigure_generic"
    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"], form | {"min_current_a": 8, "max_current_a": 20}
    )
    assert result["reason"] == "reconfigure_successful"
    data = entry.subentries[sid].data
    assert data["max_current_a"] == 20 and data["charger_type"] == "generic"
    assert "charge_switch_entity" not in data  # Cleared in the form: no switch now.


# ---------------------------------------------------------------- control


def _at(hour: int, minute: int) -> datetime:
    return datetime(2026, 1, 15, hour, minute, tzinfo=dt_util.get_default_time_zone())


async def _load(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED


async def test_G2_G4_the_number_is_lowered_and_the_switch_pauses_and_resumes(
    hass: HomeAssistant,
    meter: dict[str, str],
    easee_calls: list[tuple[str, dict[str, Any]]],
    freezer: FrozenDateTimeFactory,
) -> None:
    # As in the Easee tests: 17:30, 12 kW import, 9 A fit under 5 kWh.
    freezer.move_to(_at(17, 30))
    hass.states.async_set("sensor.ams_p", "12000", {"unit_of_measurement": "W"})
    _wallbox(hass)
    calls = _record(hass)
    entry = headroom_entry(hass, meter, [subentry("charger", "Wallbox", _generic_data())])
    await _load(hass, entry)
    assert calls == [("input_number", "set_value", {"entity_id": LIMIT, "value": 9})]
    assert easee_calls == []  # G5: no circuit limit, phase mode or offline limit either.

    calls.clear()
    hass.states.async_set(LIMIT, "9", {"unit_of_measurement": "A", "min": 0, "max": 32})
    freezer.tick(timedelta(seconds=3))
    hass.states.async_set("sensor.ams_p", "15000", {"unit_of_measurement": "W"})
    await hass.async_block_till_done()
    assert calls == [("input_boolean", "turn_off", {"entity_id": SWITCH})]

    calls.clear()
    hass.states.async_set(SWITCH, "off")
    hass.states.async_set(POWER, "0", {"unit_of_measurement": "kW"})
    hass.states.async_set("sensor.ams_p", "1000", {"unit_of_measurement": "W"})
    for _ in range(60):  # The minimum pause, then the increase hold.
        freezer.tick(timedelta(seconds=10))
        hass.states.async_set("sensor.ams_p", "1000", {"unit_of_measurement": "W"})
        await hass.async_block_till_done()
    assert calls[0] == ("input_boolean", "turn_on", {"entity_id": SWITCH})
    diagnostics = await async_get_config_entry_diagnostics(hass, entry)
    assert diagnostics["chargers"]["Wallbox"]["type"] == "generic"
    assert diagnostics["chargers"]["Wallbox"]["limit_entity"] == LIMIT


async def test_G1_a_charger_saved_before_types_existed_loads_as_easee(
    hass: HomeAssistant, meter: dict[str, str], easee_calls: list[tuple[str, dict[str, Any]]]
) -> None:
    device_id = add_easee_charger(hass, "Garage", "EH000001")
    data = charger_data(device_id)
    assert "charger_type" not in data
    entry = headroom_entry(hass, meter, [subentry("charger", "Garage", data)])
    await _load(hass, entry)
    (charger,) = entry.runtime_data.chargers.values()
    assert isinstance(charger, EaseeCharger) and not isinstance(charger, GenericCharger)
    diagnostics = await async_get_config_entry_diagnostics(hass, entry)
    assert diagnostics["chargers"]["Garage"]["type"] == "easee"
    assert diagnostics["chargers"]["Garage"]["serial"] == "EH000001"


async def test_G3_a_generic_charger_is_read_from_status_words_a_binary_sensor_or_its_power(
    hass: HomeAssistant,
) -> None:
    _wallbox(hass, limit_a=10, power_kw=0)
    by_power = GenericCharger(_generic_data())
    reading = by_power.read(hass)
    assert reading.status is ChargerStatus.CONNECTED and reading.reported_limit_a == 10
    hass.states.async_set(POWER, "4.1", {"unit_of_measurement": "kW"})
    assert by_power.read(hass).status is ChargerStatus.CHARGING

    worded = GenericCharger(_generic_data(status_entity="sensor.wallbox_state"))
    for word, status in (
        ("Disconnected", ChargerStatus.DISCONNECTED),
        ("SuspendedEV", ChargerStatus.CHARGING),  # OCPP; it draws power, so it charges.
        ("Charging", ChargerStatus.CHARGING),
        ("Charging finished", ChargerStatus.CHARGING),  # Unknown words go by the power.
        ("completed", ChargerStatus.DONE),
        ("Faulted", ChargerStatus.UNAVAILABLE),
        ("unavailable", ChargerStatus.UNAVAILABLE),
    ):
        hass.states.async_set("sensor.wallbox_state", word)
        assert worded.read(hass).status is status, word
    hass.states.async_set(POWER, "0", {"unit_of_measurement": "kW"})
    hass.states.async_set("sensor.wallbox_state", "suspended-ev")
    assert worded.read(hass).status is ChargerStatus.CONNECTED

    plugged = GenericCharger(_generic_data(status_entity="binary_sensor.wallbox_plug"))
    hass.states.async_set("binary_sensor.wallbox_plug", "off")
    assert plugged.read(hass).status is ChargerStatus.DISCONNECTED
    hass.states.async_set("binary_sensor.wallbox_plug", "on")
    assert plugged.read(hass).status is ChargerStatus.CONNECTED

    hass.states.async_set(LIMIT, "unavailable")  # K7: it cannot be controlled.
    gone = by_power.read(hass)
    assert gone.status is ChargerStatus.UNAVAILABLE and not gone.online
