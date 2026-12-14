"""Level 3: Headroom inside an in-memory Home Assistant (pytest-homeassistant-custom-component).

Run in the separate environment: ``.venv-ha/bin/pytest tests/homeassistant``.
"""

from __future__ import annotations

from collections.abc import Generator
from typing import Any

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.headroom.const import (
    CONF_HOUR,
    CONF_HOUR_BUDGET,
    CONF_POWER,
    DOMAIN,
)


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(enable_custom_integrations: None) -> Generator[None]:
    """Let Home Assistant load custom_components/headroom."""
    yield


@pytest.fixture
def meter(hass: HomeAssistant) -> dict[str, str]:
    """The AMS reader's entities, plus sensors with the wrong unit to test the pickers."""
    hass.states.async_set(
        "sensor.ams_p", "1500", {"unit_of_measurement": "W", "device_class": "power"}
    )
    hass.states.async_set("sensor.ams_p_kw", "1.5", {"unit_of_measurement": "kW"})  # no class
    hass.states.async_set(
        "sensor.ams_hour", "1.2", {"unit_of_measurement": "kWh", "device_class": "energy"}
    )
    hass.states.async_set("sensor.ams_threshold", "5", {"unit_of_measurement": "kWh"})
    for i in (1, 2, 3, 4):
        hass.states.async_set(f"sensor.ams_peak_{i}", "4", {"unit_of_measurement": "kWh"})
    hass.states.async_set(
        "sensor.wrong_power", "3", {"unit_of_measurement": "A", "device_class": "power"}
    )
    hass.states.async_set("sensor.temperature", "21", {"unit_of_measurement": "°C"})
    hass.states.async_set("sensor.car_soc", "55", {"unit_of_measurement": "%"})
    return {"power": "sensor.ams_p", "hour": "sensor.ams_hour"}


def add_easee_charger(hass: HomeAssistant, name: str, serial: str) -> str:
    """An Easee device with the entities the real integration gives, like the probe saw."""
    easee = MockConfigEntry(domain="easee", title="Easee")
    easee.add_to_hass(hass)
    device = dr.async_get(hass).async_get_or_create(
        config_entry_id=easee.entry_id, identifiers={("easee", serial)}, name=name, model="Charge"
    )
    slug = name.lower()
    ent_reg = er.async_get(hass)
    for domain, key, state, attrs in (
        ("sensor", "status", "charging", {}),
        ("sensor", "power", "7.2", {"unit_of_measurement": "kW", "device_class": "power"}),
        ("sensor", "dynamic_charger_limit", "16", {"unit_of_measurement": "A"}),
        ("sensor", "reason_for_no_current", "ok", {}),
        ("binary_sensor", "online", "on", {}),
    ):
        entry = ent_reg.async_get_or_create(
            domain,
            "easee",
            f"{serial}_{key}",
            device_id=device.id,
            config_entry=easee,
            suggested_object_id=f"{slug}_{key}",
            translation_key=key,
        )
        hass.states.async_set(entry.entity_id, state, attrs)
    return device.id


@pytest.fixture
def entry(hass: HomeAssistant, meter: dict[str, str]) -> MockConfigEntry:
    """A Headroom entry with the meter and a 5 kWh budget, not yet set up."""
    config_entry = MockConfigEntry(
        domain=DOMAIN,
        title="Headroom",
        data={},
        options={CONF_POWER: meter["power"], CONF_HOUR: meter["hour"], CONF_HOUR_BUDGET: 5.0},
    )
    config_entry.add_to_hass(hass)
    return config_entry


def schema_keys(result: dict[str, Any]) -> list[str]:
    return [str(k) for k in result["data_schema"].schema]


def selector_config(result: dict[str, Any], key: str) -> dict[str, Any]:
    for k, v in result["data_schema"].schema.items():
        if str(k) == key:
            return dict(v.config)
    raise KeyError(key)
