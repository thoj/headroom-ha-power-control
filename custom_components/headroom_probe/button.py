"""Buttons: test every way of naming the charger, restore its limit, log the report."""

from __future__ import annotations

import logging

from homeassistant.components import persistent_notification
from homeassistant.components.button import ButtonEntity
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .const import DOMAIN
from .entity import ProbeEntity
from .probe import Probe, ProbeConfigEntry

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ProbeConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Add the buttons."""
    probe = entry.runtime_data
    buttons: list[ButtonEntity] = [ReportButton(probe)]
    if probe.charger_device_id:
        buttons += [TestTargetsButton(probe), RestoreLimitButton(probe)]
    async_add_entities(buttons)


class TestTargetsButton(ProbeEntity, ButtonEntity):
    """Send the current limit once with device_id, once as target and once with charger_id."""

    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, probe: Probe) -> None:
        """Create."""
        super().__init__(probe, "test_targets", "Test all targets")

    async def async_press(self) -> None:
        """Run the test."""
        await self.probe.async_test_targets()


class RestoreLimitButton(ProbeEntity, ButtonEntity):
    """Put back the dynamic limit seen before the probe changed it."""

    def __init__(self, probe: Probe) -> None:
        """Create."""
        super().__init__(probe, "restore_limit", "Restore initial limit")

    async def async_press(self) -> None:
        """Restore."""
        await self.probe.async_restore_initial()


class ReportButton(ProbeEntity, ButtonEntity):
    """Write all eight answers to the log and to a notification."""

    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, probe: Probe) -> None:
        """Create."""
        super().__init__(probe, "report", "Log probe report")

    async def async_press(self) -> None:
        """Log and notify."""
        report = self.probe.report()
        _LOGGER.warning("%s", report)
        persistent_notification.async_create(
            self.hass, report, title="Headroom probe", notification_id=f"{DOMAIN}_report"
        )
