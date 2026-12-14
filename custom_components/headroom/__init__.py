"""Headroom: keeps the home's grid import in every clock hour under a tariff limit.

This module must not import Home Assistant at runtime, so that the control logic in
``custom_components.headroom.core`` can be imported and tested without Home Assistant
installed (requirement N5). Home Assistant types are imported for type checking only.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import HomeAssistant


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up Headroom from a config entry. The control loop arrives in step 3."""
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a config entry."""
    return True
