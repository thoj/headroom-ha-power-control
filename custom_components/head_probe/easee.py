"""Guarded access to the Easee integration (C2-C4, Testing.md level 5 safety rules)."""

from __future__ import annotations

from typing import Any, Final

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er

EASEE_DOMAIN: Final = "easee"
SERVICE_DYNAMIC_LIMIT: Final = "set_charger_dynamic_limit"
# The probe may only send the charger dynamic limit. Everything else is refused.
ALLOWED_SERVICES: Final = frozenset({SERVICE_DYNAMIC_LIMIT})
# Never called, by anything, ever (C4). Listed so the refusal message is explicit.
FORBIDDEN_SERVICES: Final = frozenset({"set_charger_max_limit", "set_circuit_max_limit"})

# The three ways the charger can be named in the call (Q1).
TARGET_STYLES: Final = ("device_id", "target", "charger_id")


class ForbiddenEaseeCallError(HomeAssistantError):
    """Raised when code asks for an Easee action the probe must not use."""


async def async_call_easee(
    hass: HomeAssistant,
    service: str,
    data: dict[str, Any],
    target: dict[str, Any] | None = None,
) -> None:
    """Call an allowed Easee action and wait for it. Refuse the two max limits."""
    if service in FORBIDDEN_SERVICES:
        raise ForbiddenEaseeCallError(f"easee.{service} is forbidden (C4)")
    if service not in ALLOWED_SERVICES:
        raise ForbiddenEaseeCallError(f"easee.{service} is not on the probe's allow list")
    await hass.services.async_call(EASEE_DOMAIN, service, data, blocking=True, target=target)


def build_call(
    style: str, device_id: str, charger_id: str | None
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    """Return (service data, target) that names the charger in the given style."""
    if style == "device_id":
        return {"device_id": device_id}, None
    if style == "target":
        return {}, {"device_id": device_id}
    if charger_id is None:
        raise HomeAssistantError("Device has no easee identifier, cannot use charger_id")
    return {"charger_id": charger_id}, None


def charger_id_of(device: dr.DeviceEntry | None) -> str | None:
    """Return the Easee serial (e.g. EH123456) from the device identifiers."""
    if device is None:
        return None
    for domain, ident in device.identifiers:
        if domain == EASEE_DOMAIN:
            return str(ident)
    return None


def _role(entry: er.RegistryEntry) -> str | None:
    key = f"{entry.translation_key or ''} {entry.unique_id} {entry.entity_id}".lower()
    if entry.domain != "sensor":
        return None
    if "dynamic_charger_limit" in key or ("dynamic" in key and "charger" in key):
        return "dynamic_limit"
    if entry.entity_id.endswith("_status") or entry.translation_key == "status":
        return "status"
    if (entry.original_device_class or entry.device_class) == "power" or key.endswith("_power"):
        return "power"
    return None


def describe_device_entities(
    hass: HomeAssistant, device_id: str
) -> tuple[dict[str, str], list[dict[str, Any]]]:
    """Return (role -> entity_id, one info dict per entity) for an Easee device (Q2)."""
    roles: dict[str, str] = {}
    infos: list[dict[str, Any]] = []
    ent_reg = er.async_get(hass)
    for entry in er.async_entries_for_device(ent_reg, device_id, include_disabled_entities=True):
        role = _role(entry)
        if role and role not in roles and entry.disabled_by is None:
            roles[role] = entry.entity_id
        state = hass.states.get(entry.entity_id)
        infos.append(
            {
                "entity_id": entry.entity_id,
                "role_guess": role,
                "unique_id": entry.unique_id,
                "translation_key": entry.translation_key,
                "device_class": entry.original_device_class,
                "unit": entry.unit_of_measurement,
                "disabled_by": str(entry.disabled_by) if entry.disabled_by else None,
                "state": state.state if state else None,
                "attributes": dict(state.attributes) if state else None,
            }
        )
    return roles, infos
