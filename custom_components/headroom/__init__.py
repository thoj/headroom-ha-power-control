"""Headroom: keeps the home's grid import in every clock hour under a tariff limit.

This module must not import Home Assistant at runtime, so that the control logic in
``custom_components.headroom.core`` can be imported and tested without Home Assistant
installed (requirement N5). Home Assistant code is imported inside the functions below.
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import HomeAssistant

PLATFORMS = ["binary_sensor", "number", "select", "sensor", "switch", "time"]


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Start the control loop for the entry."""
    from homeassistant.exceptions import ConfigEntryError  # noqa: PLC0415

    from .runtime import HeadroomRuntime  # noqa: PLC0415

    try:
        runtime = HeadroomRuntime(hass, entry)
    except ValueError as error:  # The settings do not fit together (the core's message).
        raise ConfigEntryError(str(error)) from error
    entry.runtime_data = runtime
    await runtime.async_start()
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    from .card import async_register_card  # noqa: PLC0415

    await async_register_card(hass)
    # Options and items (subentries) changed: load again with the new settings.
    entry.async_on_unload(entry.add_update_listener(_async_reload))
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Remove the entities, stop the control loop and store its state."""
    unloaded = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    await entry.runtime_data.async_stop()
    return bool(unloaded)


async def async_remove_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Delete the stored state with the entry."""
    from homeassistant.helpers.storage import Store  # noqa: PLC0415

    from .runtime import STORE_VERSION, store_key  # noqa: PLC0415

    await Store[dict[str, object]](hass, STORE_VERSION, store_key(entry.entry_id)).async_remove()
    from .card import async_unregister_card  # noqa: PLC0415

    await async_unregister_card(hass)


_RELOADS = "headroom_reloads"  # hass.data: the entries with a reload on its way.


async def _async_reload(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Load the entry again, once for changes saved together (E5 saves several items).

    Each changed item calls this in its own task, all queued before the first one runs. The
    first marks the entry and yields, so the others find the mark and leave the reload to it.
    """
    pending: set[str] = hass.data.setdefault(_RELOADS, set())
    if entry.entry_id in pending:
        return
    pending.add(entry.entry_id)
    try:
        await asyncio.sleep(0)
    finally:
        pending.discard(entry.entry_id)
    await hass.config_entries.async_reload(entry.entry_id)
