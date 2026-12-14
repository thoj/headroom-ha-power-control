"""Guarded access to the Easee integration (C2-C4, Testing.md level 5 safety rules)."""

from __future__ import annotations

from typing import Any, Final

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er

EASEE_DOMAIN: Final = "easee"
SERVICE_DYNAMIC_LIMIT: Final = "set_charger_dynamic_limit"
SERVICE_ACTION_COMMAND: Final = "action_command"
SERVICE_CIRCUIT_DYNAMIC_LIMIT: Final = "set_circuit_dynamic_limit"
# The probe may only send the charger dynamic limit (6 A or more; 0 A only from the 0 A limit
# test, see _check_charger_dynamic_limit), action_command with pause or resume (the
# pause/resume test), and the circuit dynamic limit in the narrow shapes the phase switch
# test uses (see _check_circuit_dynamic_limit). Everything else is refused.
ALLOWED_SERVICES: Final = frozenset(
    {SERVICE_DYNAMIC_LIMIT, SERVICE_ACTION_COMMAND, SERVICE_CIRCUIT_DYNAMIC_LIMIT}
)
ALLOWED_ACTION_COMMANDS: Final = frozenset({"pause", "resume"})
# Never called, by anything, ever (C4, and the phase switch test's safety rules). Listed so
# the refusal message is explicit.
FORBIDDEN_SERVICES: Final = frozenset(
    {
        "set_charger_max_limit",
        "set_circuit_max_limit",
        "set_charger_phase_mode",
        "set_circuit_offline_limit",
    }
)

# easee_hass services.py: set_circuit_dynamic_limit takes exactly one of device_id,
# charger_id or circuit_id, then current_p1, current_p2, current_p3 (A, 0 to 40) and
# time_to_live (minutes, 0 to 1080, 0 = no expiry).
CIRCUIT_TARGET_FIELDS: Final = ("device_id", "charger_id", "circuit_id")
CIRCUIT_PHASE_FIELDS: Final = ("current_p1", "current_p2", "current_p3")
CIRCUIT_TTL_FIELD: Final = "time_to_live"
CIRCUIT_MAX_A: Final = 40
CIRCUIT_MIN_P1_A: Final = 6  # phase 1 never goes below 6 A, so the circuit never stops
CIRCUIT_MAX_TTL_MIN: Final = 5  # a call that cuts a phase always expires within 5 minutes
# set_charger_dynamic_limit: never below 6 A, except exactly 0 A with allow_zero=True, which
# only the 0 A limit test passes.
CHARGER_MIN_A: Final = 6

# The three ways the charger can be named in the call (Q1).
TARGET_STYLES: Final = ("device_id", "target", "charger_id")


class ForbiddenEaseeCallError(HomeAssistantError):
    """Raised when code asks for an Easee action the probe must not use."""


async def async_call_easee(
    hass: HomeAssistant,
    service: str,
    data: dict[str, Any],
    target: dict[str, Any] | None = None,
    *,
    allow_zero: bool = False,
) -> None:
    """Call an allowed Easee action and wait for it. Refuse the max limits, the phase mode
    and the offline limit, every action_command other than pause and resume, every circuit
    dynamic limit other than the phase switch test's two shapes, and every charger dynamic
    limit below 6 A, except exactly 0 A with allow_zero=True (the 0 A limit test only)."""
    if service in FORBIDDEN_SERVICES:
        raise ForbiddenEaseeCallError(f"easee.{service} is forbidden (C4)")
    if service not in ALLOWED_SERVICES:
        raise ForbiddenEaseeCallError(f"easee.{service} is not on the probe's allow list")
    if allow_zero and service != SERVICE_DYNAMIC_LIMIT:
        raise ForbiddenEaseeCallError(f"allow_zero is only for {SERVICE_DYNAMIC_LIMIT}")
    if service == SERVICE_DYNAMIC_LIMIT:
        _check_charger_dynamic_limit(data, allow_zero=allow_zero)
    if service == SERVICE_ACTION_COMMAND:
        command = data.get(SERVICE_ACTION_COMMAND)
        if command not in ALLOWED_ACTION_COMMANDS:
            raise ForbiddenEaseeCallError(
                f"easee.action_command {command!r} is not allowed (only pause and resume)"
            )
    if service == SERVICE_CIRCUIT_DYNAMIC_LIMIT:
        _check_circuit_dynamic_limit(data, target)
    await hass.services.async_call(EASEE_DOMAIN, service, data, blocking=True, target=target)


def _check_charger_dynamic_limit(data: dict[str, Any], *, allow_zero: bool) -> None:
    """Refuse a charger dynamic limit below 6 A, except exactly 0 A with allow_zero.

    The current must be given as a number (not a string, which Home Assistant would turn
    into a number after this check).
    """
    current = data.get("current")
    if isinstance(current, bool) or not isinstance(current, int | float):
        raise ForbiddenEaseeCallError(
            f"set_charger_dynamic_limit: current must be a number (got {current!r})"
        )
    if current >= CHARGER_MIN_A:
        return
    if current == 0 and allow_zero:
        return  # the 0 A limit test, and nothing else
    if current == 0:
        raise ForbiddenEaseeCallError(
            "set_charger_dynamic_limit: 0 A is allowed only from the 0 A limit test"
        )
    raise ForbiddenEaseeCallError(
        f"set_charger_dynamic_limit: {current} A is below {CHARGER_MIN_A} A (only 0 A, and "
        "only from the 0 A limit test, may go lower)"
    )


def _check_circuit_dynamic_limit(data: dict[str, Any], target: dict[str, Any] | None) -> None:
    """Allow only the two circuit dynamic limits the phase switch test sends.

    - Phase cut: phase 1 at least 6 A, any phase may be 0 A, and a time to live of 1 to 5
      minutes, so it always expires by itself.
    - Restore: all three phases equal (at least 6 A), any time to live (0 = no expiry).

    The circuit is named in the data by exactly one of device_id, charger_id or circuit_id.
    """
    if target:
        raise ForbiddenEaseeCallError("set_circuit_dynamic_limit: name the circuit in the data")
    allowed = {*CIRCUIT_TARGET_FIELDS, *CIRCUIT_PHASE_FIELDS, CIRCUIT_TTL_FIELD}
    if extra := sorted(set(data) - allowed):
        raise ForbiddenEaseeCallError(f"set_circuit_dynamic_limit: unexpected fields {extra}")
    if sum(1 for key in CIRCUIT_TARGET_FIELDS if key in data) != 1:
        raise ForbiddenEaseeCallError(
            "set_circuit_dynamic_limit: give exactly one of device_id, charger_id, circuit_id"
        )
    phases = [data.get(key) for key in CIRCUIT_PHASE_FIELDS]
    ttl = data.get(CIRCUIT_TTL_FIELD)
    for value in (*phases, ttl):
        if isinstance(value, bool) or not isinstance(value, int):
            raise ForbiddenEaseeCallError(
                "set_circuit_dynamic_limit: all three phases and time_to_live must be given "
                f"as whole numbers (got {phases}, time_to_live {ttl!r})"
            )
    p1, p2, p3 = phases
    if not all(0 <= p <= CIRCUIT_MAX_A for p in phases) or ttl < 0:
        raise ForbiddenEaseeCallError(f"set_circuit_dynamic_limit: out of range {phases}, {ttl}")
    if p1 < CIRCUIT_MIN_P1_A:
        raise ForbiddenEaseeCallError(
            f"set_circuit_dynamic_limit: phase 1 {p1} A is below {CIRCUIT_MIN_P1_A} A"
        )
    if p1 == p2 == p3:
        return  # restore: all phases equal
    if not 1 <= ttl <= CIRCUIT_MAX_TTL_MIN:
        raise ForbiddenEaseeCallError(
            f"set_circuit_dynamic_limit: unequal phases {phases} need a time to live of 1 to "
            f"{CIRCUIT_MAX_TTL_MIN} minutes (got {ttl})"
        )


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


# (role, entity domain, keys). Matched against the translation key (without "easee_"), the
# unique_id after the charger serial, and the end of the entity id, in this order, so
# reason_for_no_current is tried before current.
ROLES: Final = (
    ("dynamic_limit", "sensor", ("dynamic_charger_limit",)),
    ("output_limit", "sensor", ("output_limit",)),
    ("reason_no_current", "sensor", ("reason_for_no_current", "reason_no_current")),
    ("phase_mode", "sensor", ("phase_mode",)),
    ("circuit_limit", "sensor", ("dynamic_circuit_limit",)),  # master charger only
    ("status", "sensor", ("status",)),
    ("session_energy", "sensor", ("session_energy",)),
    ("lifetime_energy", "sensor", ("lifetime_energy",)),
    ("power", "sensor", ("power",)),
    ("current", "sensor", ("current",)),
    ("voltage", "sensor", ("voltage",)),
    ("online", "binary_sensor", ("online",)),
)


def _names(entry: er.RegistryEntry, serial: str | None) -> set[str]:
    """Return the exact names an entity can be matched by."""
    names = {entry.entity_id.split(".", 1)[1].lower()}
    if key := (entry.translation_key or "").lower():
        names |= {key, key.removeprefix("easee_")}
    uid = str(entry.unique_id).lower()
    names.add(uid)
    if serial and uid.startswith(f"{serial.lower()}_"):
        names.add(uid[len(serial) + 1 :])
    return names


def _role(entry: er.RegistryEntry, serial: str | None = None) -> tuple[str | None, bool]:
    """Guess the role of one Easee entity. Return (role, matched by an exact name)."""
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


def describe_device_entities(
    hass: HomeAssistant, device_id: str, serial: str | None = None
) -> tuple[dict[str, str], list[dict[str, Any]]]:
    """Return (role -> entity_id, one info dict per entity) for an Easee device (Q2).

    Only enabled entities get a role. A disabled entity that would fit a role is listed
    with role_guess set and disabled_by filled in, so it can be enabled by hand.
    """
    roles: dict[str, str] = {}
    infos: list[dict[str, Any]] = []
    ent_reg = er.async_get(hass)
    entries = er.async_entries_for_device(ent_reg, device_id, include_disabled_entities=True)
    guesses = {entry.entity_id: _role(entry, serial) for entry in entries}
    for want_exact in (True, False):  # exact names win over entity id suffixes
        for entry in entries:
            role, exact = guesses[entry.entity_id]
            if role and exact == want_exact and role not in roles and entry.disabled_by is None:
                roles[role] = entry.entity_id
    for entry in entries:
        role = guesses[entry.entity_id][0]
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
