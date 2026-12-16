"""Level 3: Headroom inside an in-memory Home Assistant (pytest-homeassistant-custom-component).

Run in the separate environment: ``.venv-ha/bin/pytest tests/homeassistant``.
"""

from __future__ import annotations

from collections.abc import Generator
from typing import Any

import pytest
from homeassistant.config_entries import ConfigSubentryData
from homeassistant.core import HomeAssistant, ServiceCall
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
    hass.states.async_set(  # The meter's lifetime import: kWh and energy, but not this hour's.
        "sensor.ams_tpi", "117566.38", {"unit_of_measurement": "kWh", "device_class": "energy"}
    )
    for i in (1, 2, 3, 4):
        hass.states.async_set(f"sensor.ams_peak_{i}", "4", {"unit_of_measurement": "kWh"})
    hass.states.async_set(
        "sensor.wrong_power", "3", {"unit_of_measurement": "A", "device_class": "power"}
    )
    hass.states.async_set("sensor.temperature", "21", {"unit_of_measurement": "°C"})
    hass.states.async_set("sensor.car_soc", "55", {"unit_of_measurement": "%"})
    return {"power": "sensor.ams_p", "hour": "sensor.ams_hour"}


def add_easee_charger(
    hass: HomeAssistant,
    name: str,
    serial: str,
    circuit: tuple[str, float] | None = None,
    power_kw: float = 7.2,
    limit_a: float = 16,
) -> str:
    """An Easee device with the entities the real integration gives, like the probe saw."""
    easee = MockConfigEntry(domain="easee", title="Easee")
    easee.add_to_hass(hass)
    device = dr.async_get(hass).async_get_or_create(
        config_entry_id=easee.entry_id, identifiers={("easee", serial)}, name=name, model="Charge"
    )
    slug = name.lower()
    ent_reg = er.async_get(hass)
    for domain, key, state, attrs in (
        (
            "sensor",
            "status",
            "charging",
            {"circuit_id": circuit[0], "circuit_ratedCurrent": circuit[1]} if circuit else {},
        ),
        ("sensor", "power", str(power_kw), {"unit_of_measurement": "kW", "device_class": "power"}),
        ("sensor", "dynamic_charger_limit", str(limit_a), {"unit_of_measurement": "A"}),
        ("sensor", "reason_for_no_current", "ok", {}),
        ("binary_sensor", "online", "on", {}),
        ("switch", "smart_charging", "off", {}),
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


EASEE_SERVICES = (
    "set_charger_dynamic_limit",
    "action_command",
    "set_circuit_dynamic_limit",
    "set_circuit_offline_limit",
    "set_charger_phase_mode",
    "set_charger_max_limit",
    "set_circuit_max_limit",
)


@pytest.fixture
def easee_calls(hass: HomeAssistant) -> list[tuple[str, dict[str, Any]]]:
    """Stand-in Easee actions that record every call: (service, data)."""
    calls: list[tuple[str, dict[str, Any]]] = []

    async def record(call: ServiceCall) -> None:
        calls.append((call.service, dict(call.data)))

    for service in EASEE_SERVICES:
        hass.services.async_register("easee", service, record)
    return calls


def subentry(kind: str, title: str, data: dict[str, Any]) -> ConfigSubentryData:
    return ConfigSubentryData(data=data, subentry_type=kind, title=title, unique_id=None)


def charger_data(device_id: str, name: str = "Garage", **extra: Any) -> dict[str, Any]:
    slug = name.lower()
    return {
        "name": name,
        "device_id": device_id,
        "status_entity": f"sensor.{slug}_status",
        "power_entity": f"sensor.{slug}_power",
        "phase_mode": "three",
        "voltage": "230",
        "min_current_a": 6,
        "max_current_a": 16,
        "priority": 1,
        "car": "none",
        "control_mode": "full",
    } | extra


def headroom_entry(
    hass: HomeAssistant,
    meter: dict[str, str],
    items: list[ConfigSubentryData],
    **options: Any,
) -> MockConfigEntry:
    config_entry = MockConfigEntry(
        domain=DOMAIN,
        title="Headroom",
        data={},
        options={CONF_POWER: meter["power"], CONF_HOUR_BUDGET: 5.0} | options,
        subentries_data=items,
    )
    config_entry.add_to_hass(hass)
    return config_entry
