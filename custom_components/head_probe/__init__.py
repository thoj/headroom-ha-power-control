"""Throwaway Home Assistant probe for Headroom (step 0 in docs/Implementation.md).

Installed on the real home through HACS or by hand. Its code is not kept; only the
answers to the eight Home Assistant questions in docs/Implementation.md, step 0, are.
It uses its own domain, head_probe, so it never collides with Headroom. The name sorts
before "headroom", so HACS installs this integration from the repository while it exists.
"""

from __future__ import annotations

import asyncio
import logging
import time
from pathlib import Path
from typing import Any

from homeassistant.components.frontend import add_extra_js_url, remove_extra_js_url
from homeassistant.components.http import StaticPathConfig
from homeassistant.components.lovelace.const import LOVELACE_DATA
from homeassistant.components.lovelace.resources import ResourceStorageCollection
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.storage import Store
from homeassistant.helpers.typing import ConfigType

from .config_flow import scan_pickers
from .const import (
    CARD_FILE,
    CARD_MODE_EXTRA_JS,
    CARD_MODE_RESOURCE,
    CARD_URL,
    CARD_VERSION,
    CONF_CARD_MODE,
    DOMAIN,
    STORAGE_VERSION,
)
from .probe import Probe, ProbeConfigEntry
from .timeline import timeline_store_key

_LOGGER = logging.getLogger(__name__)

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)
PLATFORMS = [Platform.BUTTON, Platform.NUMBER, Platform.SENSOR]
CARD_URL_VERSIONED = f"{CARD_URL}?v={CARD_VERSION}"


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Serve the test card. Runs once per Home Assistant start (Q8)."""
    card = hass.data.setdefault(DOMAIN, {}).setdefault("info", {}).setdefault("card", {})
    path = Path(__file__).parent / "frontend" / CARD_FILE
    try:
        await hass.http.async_register_static_paths(
            [StaticPathConfig(CARD_URL, str(path), cache_headers=False)]
        )
    except RuntimeError as err:  # aiohttp refuses a second route for the same path
        card["static_path"] = f"failed: {err}"
    else:
        card["static_path"] = f"ok {CARD_URL}"
    _LOGGER.info("Q8 static path: %s", card["static_path"])
    return True


async def async_setup_entry(hass: HomeAssistant, entry: ProbeConfigEntry) -> bool:
    """Start the probe."""
    probe = Probe(hass, entry)
    probe.global_info["pickers"], _ = scan_pickers(hass)
    _LOGGER.info("Q4 pickers: %s", probe.global_info["pickers"])
    entry.runtime_data = probe
    await probe.async_start()
    entry.async_on_unload(probe.async_stop)
    await _async_register_card(hass, entry)
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    probe.snapshot = _snapshot(entry)
    entry.async_on_unload(entry.add_update_listener(_async_update_listener))
    if started := hass.data[DOMAIN].pop("reload_started", None):
        t0, change = started
        _record_change(probe, change, "entry reload", t0)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ProbeConfigEntry) -> bool:
    """Stop the probe. The store is written by probe.async_stop."""
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)


async def async_remove_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Remove the stores and the Lovelace resource when the probe is deleted."""
    await Store(hass, STORAGE_VERSION, f"{DOMAIN}.{entry.entry_id}").async_remove()
    await Store(hass, STORAGE_VERSION, timeline_store_key(entry.entry_id)).async_remove()
    lovelace = hass.data.get(LOVELACE_DATA)
    if lovelace is None or not isinstance(lovelace.resources, ResourceStorageCollection):
        return
    for item in lovelace.resources.async_items():
        if item["url"].split("?")[0] == CARD_URL:
            await lovelace.resources.async_delete_item(item["id"])


# ---------------------------------------------------------------------- subentries (Q5)


def _snapshot(entry: ConfigEntry) -> dict[str, Any]:
    return {
        "data": dict(entry.data),
        "options": dict(entry.options),
        "subentries": {
            sid: (s.subentry_type, s.title, dict(s.data)) for sid, s in entry.subentries.items()
        },
    }


def _record_change(probe: Probe, change: str, how: str, t0: float) -> None:
    rec = {"change": change, "how": how, "ms": round((time.perf_counter() - t0) * 1000, 1)}
    probe.changes.append(rec)
    _LOGGER.info("Q5 %s", rec)


async def _async_update_listener(hass: HomeAssistant, entry: ProbeConfigEntry) -> None:
    """Apply a change without restarting Home Assistant.

    Fired when options change and when a subentry is added, changed or deleted. Pure
    additions and deletions are applied in place; anything else reloads the entry.
    """
    t0 = time.perf_counter()
    probe = entry.runtime_data
    old, new = probe.snapshot, _snapshot(entry)
    old_subs, new_subs = old["subentries"], new["subentries"]
    added = [sid for sid in new_subs if sid not in old_subs]
    removed = [sid for sid in old_subs if sid not in new_subs]
    changed = [sid for sid in new_subs if sid in old_subs and new_subs[sid] != old_subs[sid]]
    words = [f"+{new_subs[s][0]} {new_subs[s][1]}" for s in added]
    words += [f"-{old_subs[s][0]} {old_subs[s][1]}" for s in removed]
    words += [f"~{new_subs[s][0]} {new_subs[s][1]}" for s in changed]
    if old["options"] != new["options"]:
        words.append("options")
    change = ", ".join(words) or "no visible change"

    if (added or removed) and not changed and old["options"] == new["options"]:
        for sid in added:
            for add in probe.subentry_adders:
                add(entry.subentries[sid])
        for sid in removed:
            probe.remove_charger(sid)
        # Home Assistant drops the registry entries of a deleted subentry right after
        # this listener starts (it runs eagerly), so yield once before checking.
        await asyncio.sleep(0)
        ent_reg = er.async_get(hass)
        left = [
            e.entity_id
            for e in er.async_entries_for_config_entry(ent_reg, entry.entry_id)
            if e.config_subentry_id in removed
        ]
        probe.snapshot = new
        _record_change(probe, change, f"in place, no reload (entities left: {left})", t0)
        return

    hass.data[DOMAIN]["reload_started"] = (t0, change)
    hass.config_entries.async_schedule_reload(entry.entry_id)


# ---------------------------------------------------------------------- card (Q8)


async def _async_register_card(hass: HomeAssistant, entry: ConfigEntry) -> None:
    card = hass.data[DOMAIN]["info"].setdefault("card", {})
    card["url"] = CARD_URL_VERSIONED
    if entry.options.get(CONF_CARD_MODE, CARD_MODE_RESOURCE) == CARD_MODE_EXTRA_JS:
        # Loaded on every frontend page, also with YAML dashboards; not a Lovelace resource.
        add_extra_js_url(hass, CARD_URL_VERSIONED)
        entry.async_on_unload(lambda: remove_extra_js_url(hass, CARD_URL_VERSIONED))
        card.update(mode="frontend.add_extra_js_url", registration="added, reload the browser")
        _LOGGER.info("Q8 card: %s", card)
        return

    lovelace = hass.data.get(LOVELACE_DATA)
    if lovelace is None:
        card.update(mode="none", registration="lovelace not loaded")
        return
    card["mode"] = f"lovelace resource_mode={lovelace.resource_mode}"
    resources = lovelace.resources
    if not isinstance(resources, ResourceStorageCollection):
        card["registration"] = "YAML resources: add the resource by hand"
        _LOGGER.warning(
            "Q8 Lovelace resources are kept in YAML. Add this under lovelace: resources: "
            "- url: %s  type: module",
            CARD_URL_VERSIONED,
        )
        return
    if not resources.loaded:
        await resources.async_load()
        resources.loaded = True
    for item in resources.async_items():
        if item["url"].split("?")[0] != CARD_URL:
            continue
        if item["url"] == CARD_URL_VERSIONED:
            card["registration"] = f"already registered (id {item['id']})"
        else:
            await resources.async_update_item(item["id"], {"url": CARD_URL_VERSIONED})
            card["registration"] = f"updated version (id {item['id']})"
        break
    else:
        item = await resources.async_create_item({"res_type": "module", "url": CARD_URL_VERSIONED})
        card["registration"] = f"created (id {item['id']})"
    _LOGGER.info("Q8 card: %s", card)
