"""E5: the shed order and the charger priority, each on one screen in Configure."""

from __future__ import annotations

from typing import Any
from unittest.mock import patch

from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.headroom.const import DOMAIN

from .conftest import add_easee_charger, charger_data, headroom_entry, selector_config, subentry


def _shed(kind: str, name: str, entity: str, order: int, rated_w: int = 1000) -> Any:
    data = {"name": name, "entity_id": entity, "rated_power_w": rated_w, "shed_order": order}
    return subentry(kind, name, data)


def _ids(entry: MockConfigEntry) -> dict[str, str]:
    return {s.title: sid for sid, s in entry.subentries.items()}


def _data(entry: MockConfigEntry, key: str) -> dict[str, Any]:
    return {s.title: s.data.get(key) for s in entry.subentries.values()}


async def _open(hass: HomeAssistant, entry: MockConfigEntry, step: str) -> dict[str, Any]:
    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["type"] is FlowResultType.MENU
    return await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": step}
    )


async def _loaded(hass: HomeAssistant, entry: MockConfigEntry) -> MockConfigEntry:
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


def _home(hass: HomeAssistant, meter: dict[str, str]) -> MockConfigEntry:
    """Two switches and a thermostat, set up one at a time in a muddled order."""
    for entity in ("switch.heater", "switch.dryer"):
        hass.states.async_set(entity, "on")
    hass.states.async_set("climate.living", "heat", {"temperature": 21})
    return headroom_entry(
        hass,
        meter,
        [
            _shed("load", "Heater", "switch.heater", 2, 2000),
            _shed("load", "Dryer", "switch.dryer", 1),
            _shed("thermostat", "Living", "climate.living", 1, 1500),
        ],
    )


async def test_E5_configure_is_a_menu_once_there_is_something_to_order(
    hass: HomeAssistant, meter: dict[str, str]
) -> None:
    entry = _home(hass, meter)
    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["type"] is FlowResultType.MENU
    assert result["menu_options"] == ["settings", "shed_order"]  # One charger: nothing to order.
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "settings"}
    )
    assert result["step_id"] == "settings"
    assert "hour_budget_kwh" in [str(k) for k in result["data_schema"].schema]


async def test_E5_with_nothing_to_order_configure_opens_the_settings(
    hass: HomeAssistant, entry: MockConfigEntry
) -> None:
    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "settings"


async def test_E5_L3_T5_the_shed_order_is_one_list_dragged_into_order(
    hass: HomeAssistant, meter: dict[str, str]
) -> None:
    entry = await _loaded(hass, _home(hass, meter))
    result = await _open(hass, entry, "shed_order")
    config = selector_config(result, "shed_order")
    assert config["multiple"] is True
    assert config["reorder"] is True
    # In the order the core sheds them: ties go loads first, then thermostats.
    assert config["include_entities"] == ["switch.dryer", "climate.living", "switch.heater"]
    (field,) = result["data_schema"].schema
    assert field.description == {
        "suggested_value": ["switch.dryer", "climate.living", "switch.heater"]
    }
    rows = result["description_placeholders"]["rows"].splitlines()
    assert rows == [
        "| 1 | Dryer | `switch.dryer` | 1000 W |",
        "| 2 | Living | `climate.living` | 1500 W |",
        "| 3 | Heater | `switch.heater` | 2000 W |",
    ]

    # Every item stays in the list.
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"shed_order": ["switch.heater", "switch.dryer"]}
    )
    assert result["errors"] == {"shed_order": "keep_every_item"}

    reload = hass.config_entries.async_reload
    with patch.object(hass.config_entries, "async_reload", wraps=reload) as reloads:
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"shed_order": ["switch.heater", "climate.living", "switch.dryer"]}
        )
        await hass.async_block_till_done()
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert _data(entry, "shed_order") == {"Heater": 1, "Living": 2, "Dryer": 3}
    assert reloads.call_count == 1  # Three items changed, one reload.
    config = entry.runtime_data.config
    order = {i.name: i.shed_order for i in (*config.loads, *config.thermostats)}
    assert order == {"Heater": 1, "Living": 2, "Dryer": 3}


async def test_E5_C15_charger_priority_is_one_form_and_replaces_a_dashboard_change(
    hass: HomeAssistant, meter: dict[str, str]
) -> None:
    garage = add_easee_charger(hass, "Garage", "EH000001")
    carport = add_easee_charger(hass, "Carport", "EH000002")
    entry = headroom_entry(
        hass,
        meter,
        [
            subentry("car", "Tesla", {"name": "Tesla", "capacity_kwh": 75}),
            subentry("charger", "Garage", charger_data(garage, "Garage")),
            subentry("charger", "Carport", charger_data(carport, "Carport", max_current_a=10)),
        ],
    )
    await _loaded(hass, entry)
    ids = _ids(entry)
    number = er.async_get(hass).async_get_entity_id(
        "number", DOMAIN, f"{entry.entry_id}_{ids['Garage']}_priority"
    )
    await hass.services.async_call(
        "number", "set_value", {"entity_id": number, "value": 3}, blocking=True
    )

    result = await _open(hass, entry, "charger_priority")
    fields = {str(k): k.description for k in result["data_schema"].schema}
    assert fields == {"Garage": {"suggested_value": 3}, "Carport": {"suggested_value": 1}}
    rows = result["description_placeholders"]["rows"].splitlines()
    assert rows == ["| 1 | Carport | 6–10 A |  |", "| 3 | Garage | 6–16 A |  |"]  # noqa: RUF001

    # Back to the setup's 1 for the garage: the dashboard's 3 must not win again.
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"Garage": 1, "Carport": 1}
    )
    await hass.async_block_till_done()
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert _data(entry, "priority") == {"Tesla": None, "Garage": 1, "Carport": 1}
    priority = {c.name: c.priority for c in entry.runtime_data.config.chargers}
    assert priority == {"Garage": 1, "Carport": 1}  # Equal: they share evenly (C15).
    assert float(hass.states.get(number).state) == 1

    result = await _open(hass, entry, "charger_priority")
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"Garage": 2, "Carport": 1}
    )
    await hass.async_block_till_done()
    assert _data(entry, "priority") == {"Tesla": None, "Garage": 2, "Carport": 1}
    assert float(hass.states.get(number).state) == 2
