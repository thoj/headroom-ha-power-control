"""Diagnostics download: settings, items, the stored state, the last status and the logs.

What to send back when something looks wrong: the reason log (N4), and per charger the
limit changes Headroom did not make (O12), which show another service setting the limit.
Nothing here is secret; entity ids and the notify target are kept as they are.
"""

from __future__ import annotations

from dataclasses import asdict
from typing import TYPE_CHECKING, Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant

if TYPE_CHECKING:
    from .runtime import HeadroomRuntime


def _plain(value: Any) -> Any:
    """Dataclass output with dates and enums made JSON-friendly."""
    if isinstance(value, dict):
        return {str(k): _plain(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_plain(v) for v in value]
    if hasattr(value, "isoformat"):
        return value.isoformat()
    if hasattr(value, "value") and not isinstance(value, (int, float, str, bool)):
        return value.value
    return value


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: ConfigEntry
) -> dict[str, Any]:
    """Return the diagnostics for the Headroom entry."""
    runtime: HeadroomRuntime = entry.runtime_data
    status = runtime.status
    names = {i.id: i.title for i in runtime.items}
    return {
        "settings": dict(entry.options),
        "setting_changes": runtime.overrides,
        "dry_run": runtime.dry_run,
        "status_word": runtime.status_word,
        "items": [
            {"id": i.id, "type": i.type, "title": i.title, "data": dict(i.data)}
            for i in runtime.items
        ],
        "chargers": {
            names[cid]: {
                "serial": e.serial,
                "status_entity": e.status,
                "power_entity": e.power,
                "entities_found": e.roles,
                "circuit": runtime.circuits.get(cid),
            }
            for cid, e in runtime.chargers.items()
        },
        "config_error": runtime.config_error,
        "status": None if status is None else _plain(asdict(status)),
        "reason_log": [e.to_dict() for e in reversed(runtime.sender.log)],
        "limit_changes_by_others": {
            names.get(cid, cid): [c.to_dict() for c in cs.limit_changes]
            for cid, cs in runtime.state.chargers.items()
        },
        "state": runtime.state.to_dict(),
        "setup_sent": runtime.setup_sent,
    }
