"""E1 to E3: setup flow, options and the item flows inside Home Assistant."""

from __future__ import annotations

from typing import Any

import pytest
from homeassistant.config_entries import SOURCE_USER
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType, InvalidData
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.headroom.const import DOMAIN

from .conftest import add_easee_charger, schema_keys, selector_config


async def _start(hass: HomeAssistant) -> dict[str, Any]:
    return await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})


async def test_E1_setup_needs_only_the_meter_and_an_hour_budget(
    hass: HomeAssistant, meter: dict[str, str]
) -> None:
    result = await _start(hass)
    assert result["type"] is FlowResultType.FORM
    assert "2, 5, 10, 15, 20, 25" in result["description_placeholders"]["steps"]
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"power_entity": meter["power"], "hour_budget_kwh": 5.0}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    options = result["result"].options
    assert options["power_entity"] == "sensor.ams_p"
    assert options["hour_budget_kwh"] == 5.0
    assert options["budget_mode"] == "static"  # B2
    assert options["safety_margin_kwh"] == 0.3
    assert "hour_import_entity" not in options  # left empty: none


async def test_E1_the_hour_budget_has_no_default_and_is_required(
    hass: HomeAssistant, meter: dict[str, str]
) -> None:
    result = await _start(hass)
    for key in result["data_schema"].schema:
        if str(key) == "hour_budget_kwh":
            assert key.default is vol_undefined()
    with pytest.raises(InvalidData):
        await hass.config_entries.flow.async_configure(
            result["flow_id"], {"power_entity": meter["power"]}
        )


def vol_undefined() -> Any:
    import probatio as vol

    return vol.UNDEFINED


async def test_E3_pickers_offer_only_sensors_with_a_fitting_unit(
    hass: HomeAssistant, meter: dict[str, str]
) -> None:
    result = await _start(hass)
    power = selector_config(result, "power_entity")
    assert power["include_entities"] == ["sensor.ams_p", "sensor.ams_p_kw"]  # kW with no class too
    hour = selector_config(result, "hour_import_entity")
    assert "sensor.ams_hour" in hour["include_entities"]
    assert "sensor.ams_p" not in hour["include_entities"]
    assert "sensor.temperature" not in hour["include_entities"]
    assert selector_config(result, "month_peak_entities")["multiple"] is True


@pytest.mark.parametrize(
    ("given", "field", "error"),
    [
        (
            {"month_peak_entities": [f"sensor.ams_peak_{i}" for i in (1, 2, 3, 4)]},
            "month_peak_entities",
            "too_many_peaks",
        ),
        # M2: the real home, 2026-12-15, picked Accumulated active import as the hour counter.
        ({"hour_import_entity": "sensor.ams_tpi"}, "hour_import_entity", "not_an_hour_counter"),
        ({"tariff_steps_kwh": "5, 2"}, "base", "invalid"),
        ({"tariff_steps_kwh": "two"}, "base", "invalid"),
        ({"ceiling_kwh": 3.0}, "base", "invalid"),
    ],
)
async def test_E3_settings_that_do_not_fit_are_refused(
    hass: HomeAssistant, meter: dict[str, str], given: dict[str, Any], field: str, error: str
) -> None:
    result = await _start(hass)
    user_input = {"power_entity": meter["power"], "hour_budget_kwh": 5.0} | given
    result = await hass.config_entries.flow.async_configure(result["flow_id"], user_input)
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {field: error}
    if error == "invalid":
        assert result["description_placeholders"]["error"]  # The core's own message.


@pytest.mark.parametrize(
    "given",
    [
        {"power_entity": "sensor.wrong_power"},  # device class power, unit A
        {"hour_import_entity": "sensor.temperature"},
    ],
)
async def test_E3_a_sensor_with_the_wrong_unit_is_not_offered_and_is_refused(
    hass: HomeAssistant, meter: dict[str, str], given: dict[str, Any]
) -> None:
    result = await _start(hass)
    with pytest.raises(InvalidData):
        await hass.config_entries.flow.async_configure(
            result["flow_id"], {"power_entity": meter["power"], "hour_budget_kwh": 5.0} | given
        )


async def test_E3_with_no_sensor_in_a_fitting_unit_the_picker_falls_back_to_the_device_class(
    hass: HomeAssistant,
) -> None:
    hass.states.async_set("sensor.odd", "1", {"unit_of_measurement": "A", "device_class": "power"})
    result = await _start(hass)
    power = selector_config(result, "power_entity")
    assert "include_entities" not in power
    assert power["device_class"] == ["power"]
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"power_entity": "sensor.odd", "hour_budget_kwh": 5.0}
    )
    assert result["errors"] == {"power_entity": "bad_power_unit"}  # Checked on submit too.


async def test_E1_only_one_headroom_entry(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    result = await _start(hass)
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "single_instance_allowed"


async def test_N8_N9_options_add_dry_run_and_the_window_in_a_collapsed_section(
    hass: HomeAssistant, entry: MockConfigEntry
) -> None:
    result = await hass.config_entries.options.async_init(entry.entry_id)
    keys = schema_keys(result)
    assert "dry_run" in keys
    assert "window_minutes" not in keys  # Not among the everyday settings ...
    advanced = next(v for k, v in result["data_schema"].schema.items() if str(k) == "advanced")
    assert advanced.options == {"collapsed": True}  # ... but folded away (N9).
    assert [str(k) for k in advanced.schema.schema] == ["window_minutes"]
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {
            "power_entity": "sensor.ams_p",
            "hour_budget_kwh": 4.0,
            "budget_mode": "static",
            "safety_margin_kwh": 0.3,
            "tariff_steps_kwh": "2, 5, 10",
            "dry_run": True,
            "shed_after_pause": False,
            "at_risk_first": True,
            "safety_net": True,
            "advanced": {"window_minutes": 7},
        },
    )
    assert result["type"] is FlowResultType.FORM  # 7 minutes do not divide a day
    assert result["errors"] == {"base": "invalid"}
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {
            "power_entity": "sensor.ams_p",
            "hour_budget_kwh": 4.0,
            "budget_mode": "dynamic",
            "safety_margin_kwh": 0.3,
            "tariff_steps_kwh": "2, 5, 10",
            "dry_run": True,
            "shed_after_pause": False,
            "at_risk_first": True,
            "safety_net": True,
            "advanced": {"window_minutes": 2},
        },
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.options["window_minutes"] == 2
    assert "advanced" not in entry.options  # Stored flat, as before.
    assert entry.options["dry_run"] is True
    assert entry.options["budget_mode"] == "dynamic"


async def test_N9_the_form_shows_the_current_window_and_a_save_without_it_keeps_it(
    hass: HomeAssistant, entry: MockConfigEntry
) -> None:
    hass.config_entries.async_update_entry(entry, options=entry.options | {"window_minutes": 2})
    result = await hass.config_entries.options.async_init(entry.entry_id)
    advanced = next(v for k, v in result["data_schema"].schema.items() if str(k) == "advanced")
    (window,) = advanced.schema.schema
    assert window.description == {"suggested_value": 2}
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {
            "power_entity": "sensor.ams_p",
            "hour_budget_kwh": 4.0,
            "budget_mode": "static",
            "safety_margin_kwh": 0.3,
            "tariff_steps_kwh": "2, 5, 10",
            "dry_run": False,
            "shed_after_pause": False,
            "at_risk_first": True,
            "safety_net": True,
        },
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.options["window_minutes"] == 2


# ---------------------------------------------------------------- items (E2)


async def _sub(hass: HomeAssistant, entry: MockConfigEntry, kind: str) -> dict[str, Any]:
    return await hass.config_entries.subentries.async_init(
        (entry.entry_id, kind), context={"source": SOURCE_USER}
    )


async def _add_car(hass: HomeAssistant, entry: MockConfigEntry, name: str = "Tesla") -> str:
    result = await _sub(hass, entry, "car")
    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"], {"name": name, "capacity_kwh": 75.0}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    return next(sid for sid, s in entry.subentries.items() if s.title == name)


async def _charger_form(
    hass: HomeAssistant, entry: MockConfigEntry, kind: str = "easee"
) -> dict[str, Any]:
    """G1: a new charger starts with its type."""
    result = await _sub(hass, entry, "charger")
    assert result["type"] is FlowResultType.MENU
    assert result["menu_options"] == ["easee", "generic"]
    return await hass.config_entries.subentries.async_configure(
        result["flow_id"], {"next_step_id": kind}
    )


async def _add_charger(
    hass: HomeAssistant, entry: MockConfigEntry, device_id: str, name: str, car: str = "none"
) -> dict[str, Any]:
    result = await _charger_form(hass, entry)
    return await hass.config_entries.subentries.async_configure(
        result["flow_id"], {"name": name, "device_id": device_id, "car": car}
    )


async def test_E2_a_charger_is_added_with_its_entities_found_from_the_device(
    hass: HomeAssistant, entry: MockConfigEntry
) -> None:
    device_id = add_easee_charger(hass, "Garage", "EH000001")
    car = await _add_car(hass, entry)
    result = await _add_charger(hass, entry, device_id, "Garage", car)
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "entities"
    status = selector_config(result, "status_entity")
    assert "sensor.garage_status" in status["include_entities"]
    suggested = {
        str(k): k.description["suggested_value"]
        for k in result["data_schema"].schema
        if k.description
    }
    assert suggested == {
        "status_entity": "sensor.garage_status",
        "power_entity": "sensor.garage_power",
    }
    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"],
        {"status_entity": "sensor.garage_status", "power_entity": "sensor.garage_power"},
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    (charger,) = [s for s in entry.subentries.values() if s.subentry_type == "charger"]
    assert charger.title == "Garage"
    assert charger.data["car"] == car
    assert charger.data["phase_mode"] == "three"
    assert charger.data["priority"] == 1
    assert charger.data["status_entity"] == "sensor.garage_status"
    assert charger.data["charger_type"] == "easee"


async def test_E2_a_charger_must_be_an_easee_device_and_added_once(
    hass: HomeAssistant, entry: MockConfigEntry
) -> None:
    device_id = add_easee_charger(hass, "Garage", "EH000001")
    result = await _add_charger(hass, entry, device_id, "Garage")
    await hass.config_entries.subentries.async_configure(
        result["flow_id"],
        {"status_entity": "sensor.garage_status", "power_entity": "sensor.garage_power"},
    )
    again = await _add_charger(hass, entry, device_id, "Garage 2")
    assert again["errors"] == {"device_id": "already_added"}
    other = MockConfigEntry(domain="easee")
    other.add_to_hass(hass)
    from homeassistant.helpers import device_registry as dr

    plain = dr.async_get(hass).async_get_or_create(
        config_entry_id=other.entry_id, identifiers={("other", "x")}, name="Not a charger"
    )
    result = await _add_charger(hass, entry, plain.id, "X")
    assert result["errors"] == {"device_id": "not_easee"}


async def test_E2_one_car_cannot_be_linked_to_two_chargers(
    hass: HomeAssistant, entry: MockConfigEntry
) -> None:
    car = await _add_car(hass, entry)
    for name, serial in (("Hoyre", "EH000001"), ("Venstre", "EH000002")):
        device_id = add_easee_charger(hass, name, serial)
        result = await _add_charger(hass, entry, device_id, name, car)
        if name == "Hoyre":
            result = await hass.config_entries.subentries.async_configure(
                result["flow_id"],
                {"status_entity": "sensor.hoyre_status", "power_entity": "sensor.hoyre_power"},
            )
            assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["errors"] == {"base": "invalid"}
    assert "linked to two chargers" in result["description_placeholders"]["error"]


async def test_E2_the_power_entity_must_be_in_W_or_kW(
    hass: HomeAssistant, entry: MockConfigEntry
) -> None:
    device_id = add_easee_charger(hass, "Garage", "EH000001")
    result = await _add_charger(hass, entry, device_id, "Garage")
    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"],
        {
            "status_entity": "sensor.garage_status",
            "power_entity": "sensor.garage_dynamic_charger_limit",
        },
    )
    assert result["errors"] == {"power_entity": "bad_power_unit"}


async def test_E2_a_minimum_above_the_maximum_is_refused_with_the_cores_words(
    hass: HomeAssistant, entry: MockConfigEntry
) -> None:
    device_id = add_easee_charger(hass, "Garage", "EH000001")
    result = await _charger_form(hass, entry)
    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"],
        {"name": "Garage", "device_id": device_id, "min_current_a": 20, "max_current_a": 10},
    )
    assert result["errors"] == {"base": "invalid"}
    assert result["description_placeholders"]["error"] == (
        "Garage: minimum current is above maximum current"
    )


async def test_E2_reconfigure_a_charger_keeps_its_entities(
    hass: HomeAssistant, entry: MockConfigEntry
) -> None:
    device_id = add_easee_charger(hass, "Garage", "EH000001")
    result = await _add_charger(hass, entry, device_id, "Garage")
    await hass.config_entries.subentries.async_configure(
        result["flow_id"],
        {"status_entity": "sensor.garage_status", "power_entity": "sensor.garage_power"},
    )
    sid = next(iter(entry.subentries))
    result = await entry.start_subentry_reconfigure_flow(hass, sid)
    assert result["step_id"] == "reconfigure"
    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"],
        {"name": "Garage", "device_id": device_id, "car": "none", "max_current_a": 20},
    )
    assert result["step_id"] == "entities"
    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"],
        {"status_entity": "sensor.garage_status", "power_entity": "sensor.garage_power"},
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reconfigure_successful"
    assert entry.subentries[sid].data["max_current_a"] == 20


async def test_E2_car_settings_are_checked_by_the_core(
    hass: HomeAssistant, entry: MockConfigEntry
) -> None:
    result = await _sub(hass, entry, "car")
    with pytest.raises(InvalidData):  # Not a % sensor: not offered.
        await hass.config_entries.subentries.async_configure(
            result["flow_id"],
            {"name": "Car", "capacity_kwh": 60.0, "soc_entity": "sensor.temperature"},
        )
    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"],
        {
            "name": "Car",
            "capacity_kwh": 60.0,
            "soc_entity": "sensor.car_soc",
            "not_before": "22:00:00",
        },
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    (car,) = entry.subentries.values()
    assert car.data["ready_by"] == "07:00:00"
    assert car.data["not_before"] == "22:00:00"


async def test_E2_loads_and_thermostats_share_one_shed_order(
    hass: HomeAssistant, entry: MockConfigEntry
) -> None:
    hass.states.async_set("switch.heater", "on")
    hass.states.async_set("climate.living", "heat")
    result = await _sub(hass, entry, "load")
    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"], {"name": "Heater", "entity_id": "switch.heater", "rated_power_w": 2000}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    result = await _sub(hass, entry, "thermostat")
    order = next(k for k in result["data_schema"].schema if str(k) == "shed_order")
    assert order.default() == 2
    with pytest.raises(InvalidData):  # turn down above 10 °C
        await hass.config_entries.subentries.async_configure(
            result["flow_id"],
            {
                "name": "Living",
                "entity_id": "climate.living",
                "rated_power_w": 1500,
                "turn_down_c": 12,
            },
        )
    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"], {"name": "Living", "entity_id": "climate.living", "rated_power_w": 1500}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    data = {s.title: s.data for s in entry.subentries.values()}
    assert data["Heater"]["min_off_min"] == 5
    assert data["Living"]["turn_down_c"] == 3
