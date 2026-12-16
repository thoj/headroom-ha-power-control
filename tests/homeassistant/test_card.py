"""Level 3: the card is served and registered as a dashboard resource, and the icon (D1, D11)."""

from __future__ import annotations

import logging
from typing import Any

import pytest
from homeassistant.components.lovelace.const import LOVELACE_DATA
from homeassistant.core import HomeAssistant
from homeassistant.setup import async_setup_component

from custom_components.headroom.card import CARD_URL, card_url

from .conftest import headroom_entry


def _resources(hass: HomeAssistant) -> list[dict[str, Any]]:
    return [
        item
        for item in hass.data[LOVELACE_DATA].resources.async_items()
        if str(item["url"]).startswith(CARD_URL)
    ]


async def test_D1_the_card_is_served_and_registered_once_and_removed_with_the_entry(
    hass: HomeAssistant, hass_client: Any, meter: dict[str, str]
) -> None:
    assert await async_setup_component(hass, "http", {})
    assert await async_setup_component(hass, "lovelace", {})
    entry = headroom_entry(hass, meter, [])
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    (item,) = _resources(hass)
    assert item["url"] == card_url()  # with the content hash, so browsers fetch a new card
    assert item["type"] == "module"
    client = await hass_client()
    response = await client.get(CARD_URL)
    assert response.status == 200
    assert 'customElements.define("headroom-card"' in await response.text()
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert len(_resources(hass)) == 1  # not added twice
    await hass.config_entries.async_remove(entry.entry_id)
    await hass.async_block_till_done()
    assert _resources(hass) == []


async def test_D1_an_old_card_version_is_updated(
    hass: HomeAssistant, meter: dict[str, str]
) -> None:
    assert await async_setup_component(hass, "lovelace", {})
    resources = hass.data[LOVELACE_DATA].resources
    await resources.async_load()
    resources.loaded = True
    await resources.async_create_item({"res_type": "module", "url": f"{CARD_URL}?v=old"})
    entry = headroom_entry(hass, meter, [])
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    (item,) = _resources(hass)
    assert item["url"] == card_url()


async def test_D11_with_yaml_dashboards_the_log_gives_the_resource_line(
    hass: HomeAssistant, meter: dict[str, str], caplog: pytest.LogCaptureFixture
) -> None:
    assert await async_setup_component(hass, "lovelace", {"lovelace": {"resource_mode": "yaml"}})
    entry = headroom_entry(hass, meter, [])
    with caplog.at_level(logging.WARNING):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    assert f"url: {CARD_URL}" in caplog.text
    assert "type: module" in caplog.text


async def test_the_icon_is_served_from_the_integrations_own_brand_folder(
    hass: HomeAssistant, hass_client: Any
) -> None:
    assert await async_setup_component(hass, "http", {})
    assert await async_setup_component(hass, "brands", {})
    client = await hass_client()
    for image in ("icon.png", "icon@2x.png", "dark_icon.png"):  # dark falls back to icon.png
        response = await client.get(f"/api/brands/integration/headroom/{image}")
        assert response.status == 200, image
        assert (await response.read()).startswith(b"\x89PNG"), image
