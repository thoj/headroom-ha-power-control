"""Download diagnostics: every measurement behind the eight answers."""

from __future__ import annotations

from typing import Any

from homeassistant.core import HomeAssistant

from .probe import ProbeConfigEntry


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: ProbeConfigEntry
) -> dict[str, Any]:
    """Return configuration and all summaries with details."""
    return {
        "data": dict(entry.data),
        "options": dict(entry.options),
        "summaries": entry.runtime_data.summaries(),
    }
