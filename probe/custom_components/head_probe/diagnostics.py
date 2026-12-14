"""Download diagnostics: every measurement behind the answers, and the timeline."""

from __future__ import annotations

from typing import Any

from homeassistant.core import HomeAssistant

from .probe import ProbeConfigEntry


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: ProbeConfigEntry
) -> dict[str, Any]:
    """Return configuration, all summaries with details, and the whole timeline."""
    probe = entry.runtime_data
    return {
        "data": dict(entry.data),
        "options": dict(entry.options),
        "subentries": {
            sid: {"type": s.subentry_type, "title": s.title, "data": dict(s.data)}
            for sid, s in entry.subentries.items()
        },
        "summaries": probe.summaries(),
        "timeline": probe.timeline.as_diagnostics(),
    }
