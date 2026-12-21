"""The Easee type in Home Assistant: find, read and set up an Easee charger (C2, C3, E3).

The entities come from the Easee integration's device. The role matching is the probe's
(``probe/custom_components/head_probe/easee.py``), proven on the real home: exact names
(translation key, unique id after the serial, entity id) win over entity id suffixes.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any, Final

import probatio as vol
from homeassistant.core import HomeAssistant, State
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import selector as sel

from ..const import (
    CHARGER_EASEE,
    CONF_DEVICE,
    CONF_ITEM_POWER,
    CONF_STATUS,
    ENERGY_UNITS,
    POWER_UNITS,
)
from ..core import ChargerReading, ChargerStatus
from ..form import unit_ok
from ..readers import UNUSABLE, number
from .base import BoundCharger, ChargerDriver
from .easee_actions import DOMAIN as EASEE_DOMAIN
from .easee_actions import EaseeActions

# easee_hass status sensor states (its translation keys). Easee has no paused status: after
# a pause it reports awaiting_start. An error is treated like an offline charger (K7).
EASEE_STATUS: Mapping[str, ChargerStatus] = {
    "disconnected": ChargerStatus.DISCONNECTED,
    "awaiting_start": ChargerStatus.CONNECTED,
    "ready_to_charge": ChargerStatus.CONNECTED,
    "awaiting_authorization": ChargerStatus.CONNECTED,
    "awaiting_authentication": ChargerStatus.CONNECTED,
    "deauthenticating": ChargerStatus.CONNECTED,
    "charging": ChargerStatus.CHARGING,
    "completed": ChargerStatus.DONE,
    "error": ChargerStatus.UNAVAILABLE,
}

# Attributes of easee_hass's status sensor that name the charger's circuit (probe 0.0.3).
ATTR_CIRCUIT_ID = "circuit_id"
ATTR_CIRCUIT_RATING = "circuit_ratedCurrent"

# (role, entity domain, keys). reason_for_no_current is tried before current.
ROLES: Final = (
    ("dynamic_limit", "sensor", ("dynamic_charger_limit",)),
    ("reason_no_current", "sensor", ("reason_for_no_current", "reason_no_current")),
    ("status", "sensor", ("status",)),
    ("session_energy", "sensor", ("session_energy",)),
    ("power", "sensor", ("power",)),
    ("current", "sensor", ("current",)),
    ("online", "binary_sensor", ("online",)),
    ("smart_charging", "switch", ("smart_charging",)),
)


def charger_id_of(device: dr.AnyDeviceEntry | None) -> str | None:
    """The Easee serial (EH123456) from the device's identifiers."""
    if not isinstance(device, dr.DeviceEntry):  # None, or a child device: no charger.
        return None
    for domain, ident in device.identifiers:
        if domain == EASEE_DOMAIN:
            return str(ident)
    return None


def is_easee_charger(hass: HomeAssistant, device_id: str) -> bool:
    """True for a device of the Easee integration that has a charger serial."""
    return charger_id_of(dr.async_get(hass).async_get(device_id)) is not None


def _names(entry: er.RegistryEntry, serial: str | None) -> set[str]:
    names = {entry.entity_id.split(".", 1)[1].lower()}
    if key := (entry.translation_key or "").lower():
        names |= {key, key.removeprefix("easee_")}
    uid = str(entry.unique_id).lower()
    names.add(uid)
    if serial and uid.startswith(f"{serial.lower()}_"):
        names.add(uid[len(serial) + 1 :])
    return names


def _role(entry: er.RegistryEntry, serial: str | None) -> tuple[str | None, bool]:
    names = _names(entry, serial)
    object_id = entry.entity_id.split(".", 1)[1].lower()
    for role, domain, keys in ROLES:
        if entry.domain == domain and names.intersection(keys):
            return role, True
    for role, domain, keys in ROLES:
        if entry.domain == domain and any(object_id.endswith(f"_{key}") for key in keys):
            return role, False
    if entry.domain == "sensor" and (entry.original_device_class or entry.device_class) == "power":
        return "power", False
    return None, False


def charger_entities(hass: HomeAssistant, device_id: str) -> dict[str, str]:
    """Role -> entity id for the enabled entities of one Easee charger device."""
    serial = charger_id_of(dr.async_get(hass).async_get(device_id))
    entries = er.async_entries_for_device(er.async_get(hass), device_id)
    guesses = {e.entity_id: _role(e, serial) for e in entries}
    roles: dict[str, str] = {}
    for want_exact in (True, False):
        for entry in entries:
            role, exact = guesses[entry.entity_id]
            if role and exact == want_exact and role not in roles:
                roles[role] = entry.entity_id
    return roles


def device_sensors(hass: HomeAssistant, device_id: str) -> list[str]:
    """Every enabled sensor of the device, for the status and power pickers."""
    return sorted(
        e.entity_id
        for e in er.async_entries_for_device(er.async_get(hass), device_id)
        if e.domain == "sensor"
    )


def _usable_text(state: State | None) -> str | None:
    return None if state is None or state.state in UNUSABLE else state.state


def _switch_on(state: State | None) -> bool | None:
    return None if state is None or state.state not in ("on", "off") else state.state == "on"


@dataclass
class EaseeCharger(BoundCharger):
    """One Easee charger: the entities picked in setup, the rest found from its device."""

    serial: str | None
    status: str
    power: str
    roles: dict[str, str] = field(default_factory=dict)

    def __post_init__(self) -> None:
        self.actions = EaseeActions(self.serial)

    def get(self, hass: HomeAssistant, role: str) -> State | None:
        entity_id = self.roles.get(role)
        return hass.states.get(entity_id) if entity_id else None

    def read(self, hass: HomeAssistant) -> ChargerReading:
        """Unknown status values count as connected; unusable as unavailable."""
        status_state = hass.states.get(self.status)
        online_state = self.get(hass, "online")
        online = online_state is None or online_state.state != "off"
        if status_state is None or status_state.state in UNUSABLE or not online:
            return ChargerReading(status=ChargerStatus.UNAVAILABLE, online=False)
        status = EASEE_STATUS.get(status_state.state.lower(), ChargerStatus.CONNECTED)
        power = hass.states.get(self.power)
        return ChargerReading(
            status=status,
            power_w=number(power, POWER_UNITS) or 0.0,
            power_changed_at=power.last_changed if power is not None else None,
            reported_limit_a=number(self.get(hass, "dynamic_limit")),
            online=status is not ChargerStatus.UNAVAILABLE,
            session_energy_kwh=number(self.get(hass, "session_energy"), ENERGY_UNITS),
            current_a=number(self.get(hass, "current")),
            reason=_usable_text(self.get(hass, "reason_no_current")),
            smart_charging=_switch_on(self.get(hass, "smart_charging")),
        )

    def circuit(self, hass: HomeAssistant) -> tuple[str, float] | None:
        """The circuit id and rating from the status attributes, when it gives them."""
        state = hass.states.get(self.status)
        if state is None:
            return None
        circuit = state.attributes.get(ATTR_CIRCUIT_ID)
        rating = state.attributes.get(ATTR_CIRCUIT_RATING)
        try:
            return (str(circuit), float(rating)) if circuit is not None and rating else None
        except (TypeError, ValueError):
            return None

    def diagnostics(self) -> dict[str, Any]:
        return {
            "serial": self.serial,
            "status_entity": self.status,
            "power_entity": self.power,
            "entities_found": self.roles,
        }


class EaseeDriver(ChargerDriver):
    """An Easee charger through the Easee integration (C2)."""

    key = CHARGER_EASEE
    identity = CONF_DEVICE
    kept = (CONF_STATUS, CONF_ITEM_POWER)

    def bind(self, hass: HomeAssistant, data: Mapping[str, Any]) -> EaseeCharger:
        device_id = str(data[CONF_DEVICE])
        return EaseeCharger(
            serial=charger_id_of(dr.async_get(hass).async_get(device_id)),
            status=str(data[CONF_STATUS]),
            power=str(data[CONF_ITEM_POWER]),
            roles=charger_entities(hass, device_id),
        )

    def fields(self, hass: HomeAssistant) -> dict[Any, Any]:
        return {
            vol.Required(CONF_DEVICE): sel.DeviceSelector(
                sel.DeviceSelectorConfig(
                    filter=sel.DeviceFilterSelectorConfig(integration=EASEE_DOMAIN)
                )
            )
        }

    def check(self, hass: HomeAssistant, data: Mapping[str, Any]) -> dict[str, str]:
        return {} if is_easee_charger(hass, str(data[CONF_DEVICE])) else {CONF_DEVICE: "not_easee"}

    def entities_schema(self, hass: HomeAssistant, data: Mapping[str, Any]) -> vol.Schema:
        sensors = device_sensors(hass, str(data[CONF_DEVICE]))
        config = sel.EntitySelectorConfig(domain="sensor")
        if sensors:
            config["include_entities"] = sensors
        return vol.Schema(
            {
                vol.Required(CONF_STATUS): sel.EntitySelector(config),
                vol.Required(CONF_ITEM_POWER): sel.EntitySelector(config),
            }
        )

    def entities_suggested(self, hass: HomeAssistant, data: Mapping[str, Any]) -> dict[str, Any]:
        roles = charger_entities(hass, str(data[CONF_DEVICE]))
        suggested = {
            CONF_STATUS: data.get(CONF_STATUS, roles.get("status")),
            CONF_ITEM_POWER: data.get(CONF_ITEM_POWER, roles.get("power")),
        }
        return {k: v for k, v in suggested.items() if v}

    def check_entities(self, hass: HomeAssistant, data: Mapping[str, Any]) -> dict[str, str]:
        if not unit_ok(hass, data[CONF_ITEM_POWER], POWER_UNITS):
            return {CONF_ITEM_POWER: "bad_power_unit"}
        return {}
