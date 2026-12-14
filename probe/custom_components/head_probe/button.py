"""Buttons: test every way of naming the charger, restore its limit, log the report, and
run the circuit split test, the pause/resume test, the phase switch test, the 0 A limit test
and the resume order test. Only presses (and the number) send anything to a charger or
circuit."""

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
        buttons += [
            TestTargetsButton(probe),
            RestoreLimitButton(probe),
            SplitTestButton(probe),
            PauseTestButton(probe),
            PhaseSwitchTestButton(probe),
            ZeroLimitTestButton(probe),
            ResumeOrderTestButton(probe),
        ]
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


class SplitTestButton(ProbeEntity, ButtonEntity):
    """Hold three pairs of dynamic limits on two charging cars, then restore both.

    Refused unless both chargers report charging. Pressing it again aborts the test.
    """

    def __init__(self, probe: Probe) -> None:
        """Create."""
        super().__init__(probe, "split_test", "Run circuit split test")

    async def async_press(self) -> None:
        """Start or abort. The test runs in the background."""
        await self.probe.split.async_press()


class PauseTestButton(ProbeEntity, ButtonEntity):
    """Pause the first charging charger with easee.action_command, watch, resume, watch.

    Refused unless a watched charger reports charging. Pressing it again resumes at once.
    """

    def __init__(self, probe: Probe) -> None:
        """Create."""
        super().__init__(probe, "pause_test", "Run pause/resume test")

    async def async_press(self) -> None:
        """Start or abort. The test runs in the background."""
        await self.probe.pause.async_press()


class PhaseSwitchTestButton(ProbeEntity, ButtonEntity):
    """Set the circuit dynamic limit to one phase for 3 minutes, then back to three phases,
    and record both chargers on the circuit.

    Refused unless a charger on the circuit has a car connected and no other test runs.
    Pressing it again restores three phases at once.
    """

    def __init__(self, probe: Probe) -> None:
        """Create."""
        super().__init__(probe, "phase_switch_test", "Run phase switch test")

    async def async_press(self) -> None:
        """Start or abort. The test runs in the background."""
        await self.probe.phase.async_press()


class ZeroLimitTestButton(ProbeEntity, ButtonEntity):
    """Set the first watched charger's dynamic limit to 0 A for 2 minutes, then back to the
    limit it had, and record what the charger reports.

    Refused unless that charger is charging, its limit can be read and no other test runs.
    Pressing it again puts the limit back at once.
    """

    def __init__(self, probe: Probe) -> None:
        """Create."""
        super().__init__(probe, "zero_limit_test", "Run 0 A limit test")

    async def async_press(self) -> None:
        """Start or abort. The test runs in the background."""
        await self.probe.zero.async_press()


class ResumeOrderTestButton(ProbeEntity, ButtonEntity):
    """Pause the first watched charger, resume it and send a dynamic limit the moment resume
    returns, record 90 s, then put the limit from before back.

    Refused unless that charger is charging, its limit can be read and no other test runs.
    Pressing it again resumes (if needed) and puts the limit back at once.
    """

    def __init__(self, probe: Probe) -> None:
        """Create."""
        super().__init__(probe, "resume_order_test", "Run resume order test")

    async def async_press(self) -> None:
        """Start or abort. The test runs in the background."""
        await self.probe.resume.async_press()


class ReportButton(ProbeEntity, ButtonEntity):
    """Write all answers to the log and to a notification."""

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
