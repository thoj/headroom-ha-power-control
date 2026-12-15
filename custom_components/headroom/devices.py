"""Find an Easee charger's entities from its device (C2, E3).

The role matching is the probe's (``probe/custom_components/head_probe/easee.py``), proven on
the real home: exact names (translation key, unique id after the serial, entity id) win over
entity id suffixes.
"""

from __future__ import annotations

from typing import Final

from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er

from .easee import DOMAIN as EASEE_DOMAIN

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
