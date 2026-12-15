"""Serve the status card and register it as a dashboard resource (D1, D11).

The card file is served at a fixed path, with the hash of its content in the resource URL,
so a browser fetches a new card after an update. In storage mode the resource is created or
updated at setup and removed with the entry. Dashboards kept in YAML cannot be registered to:
the log gives the one resource line to add by hand (D11). This is the probe's method (Q8),
which worked on the real home.
"""

from __future__ import annotations

import hashlib
import logging
from pathlib import Path
from typing import Final

from homeassistant.components.http.server import StaticPathConfig
from homeassistant.components.lovelace.const import LOVELACE_DATA
from homeassistant.components.lovelace.resources import ResourceStorageCollection
from homeassistant.core import HomeAssistant

from .const import DOMAIN

_LOGGER = logging.getLogger(__package__)

CARD_FILE: Final = "headroom-card.js"
CARD_PATH: Final = Path(__file__).parent / "frontend" / CARD_FILE
CARD_URL: Final = f"/{DOMAIN}/{CARD_FILE}"


def card_url() -> str:
    """The resource URL: the served path plus the hash of the card's content."""
    digest = hashlib.sha256(CARD_PATH.read_bytes()).hexdigest()[:12]
    return f"{CARD_URL}?v={digest}"


async def async_serve_card(hass: HomeAssistant) -> None:
    """Serve the card file, once per Home Assistant start (a reload keeps the route)."""
    flags = hass.data.setdefault(DOMAIN, {})
    if flags.get("card_served"):
        return
    flags["card_served"] = True
    try:
        await hass.http.async_register_static_paths(
            [StaticPathConfig(CARD_URL, str(CARD_PATH), cache_headers=False)]
        )
    except RuntimeError:  # Already served: Home Assistant runs async_setup once.
        _LOGGER.debug("The Headroom card is already served")


async def async_register_card(hass: HomeAssistant) -> str:
    """Serve the card, then create or update its dashboard resource. Returns what was done."""
    await async_serve_card(hass)
    url = await hass.async_add_executor_job(card_url)
    lovelace = hass.data.get(LOVELACE_DATA)
    if lovelace is None:
        return "dashboards not loaded"
    resources = lovelace.resources
    if not isinstance(resources, ResourceStorageCollection):
        _LOGGER.warning(
            "Dashboard resources are kept in YAML, so Headroom cannot add its card. Add this "
            "under lovelace: resources: - url: %s  type: module",
            CARD_URL,
        )
        return "yaml"
    if not resources.loaded:
        await resources.async_load()
        resources.loaded = True
    for item in resources.async_items():
        if str(item["url"]).split("?")[0] != CARD_URL:
            continue
        if item["url"] == url:
            return "registered"
        await resources.async_update_item(item["id"], {"url": url})
        return "updated"
    await resources.async_create_item({"res_type": "module", "url": url})
    return "created"


async def async_unregister_card(hass: HomeAssistant) -> None:
    """Remove the resource with the entry."""
    lovelace = hass.data.get(LOVELACE_DATA)
    if lovelace is None or not isinstance(lovelace.resources, ResourceStorageCollection):
        return
    for item in list(lovelace.resources.async_items()):
        if str(item["url"]).split("?")[0] == CARD_URL:
            await lovelace.resources.async_delete_item(item["id"])
