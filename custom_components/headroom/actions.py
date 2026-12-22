"""Send the core's commands as Home Assistant actions (the write side).

Every command is logged with its reason (N4) and kept in the reason log, except a routine
safety-net renewal that went through: only the latest of those is kept, so they do not push
real actions out of the log. In dry run (N8)
nothing goes to chargers, loads or thermostats; notifications are still sent, since they
only tell the user. The two maximum limit actions are refused here as well as never made
(C4). A failed call is logged and does not stop the others: the core reads the result back
(U4) and sends again when a limit did not take.
"""

from __future__ import annotations

import logging
from collections import deque
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.util import dt as dt_util

from .chargers import FORBIDDEN_CALLS, ChargerActions, ServiceCall
from .const import CONF_ENTITY
from .core import (
    Command,
    Notify,
    SetCircuitLimit,
    SetThermostat,
    TurnOffLoad,
    TurnOnLoad,
)

_LOGGER = logging.getLogger(__package__)

LOG_KEPT = 100


class ForbiddenActionError(HomeAssistantError):
    """An action Headroom must never call (C4)."""


@dataclass(frozen=True)
class LogEntry:
    """One action in the reason log (N4)."""

    at: datetime
    reason: str
    action: str  # domain.service, or "notify"
    sent: bool  # False in dry run, or when the call failed
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "at": self.at.isoformat(),
            "reason": self.reason,
            "action": self.action,
            "sent": self.sent,
            "error": self.error,
        }


def _target(command: Command) -> str | None:
    return getattr(command, "charger_id", None)


class Sender:
    """Turns commands into action calls, in order, one after the other."""

    def __init__(
        self,
        hass: HomeAssistant,
        chargers: Mapping[str, ChargerActions],
        items: Mapping[str, Mapping[str, Any]],
        notify_target: str | None,
    ) -> None:
        self.hass = hass
        self._chargers = chargers  # each charger's type turns its commands into calls
        self._items = items  # load and thermostat subentry data by id
        self._notify = notify_target
        self.log: deque[LogEntry] = deque(maxlen=LOG_KEPT)
        self.last_renewal: LogEntry | None = None  # N4: routine renewals are not in the log

    def call_for(self, command: Command) -> ServiceCall | None:
        """The action for one command, or None for a notification with no target."""
        match command:
            case Notify(reason=message):
                if not self._notify:
                    return None
                domain, _, service = self._notify.partition(".")
                return ServiceCall(domain, service, {"title": "Headroom", "message": message})
            case TurnOffLoad(load_id=item) | TurnOnLoad(load_id=item):
                service = "turn_off" if isinstance(command, TurnOffLoad) else "turn_on"
                return ServiceCall("switch", service, {"entity_id": self._items[item][CONF_ENTITY]})
            case SetThermostat(thermostat_id=item, target_c=target):
                return ServiceCall(
                    "climate",
                    "set_temperature",
                    {"entity_id": self._items[item][CONF_ENTITY], "temperature": target},
                )
        charger = _target(command)
        if charger is None or charger not in self._chargers:
            raise HomeAssistantError(f"no charger {charger}")
        return self._chargers[charger].call(command)

    async def send(self, commands: Iterable[Command], dry_run: bool) -> None:
        """Send each command in order. Resume and the limit after it go out back to back."""
        for command in commands:
            await self._send_one(command, dry_run)

    async def _send_one(self, command: Command, dry_run: bool) -> None:
        now = dt_util.now()
        routine = isinstance(command, SetCircuitLimit) and command.routine
        try:
            call = self.call_for(command)
        except (HomeAssistantError, LookupError) as error:
            self._record(now, command.reason, "?", sent=False, error=str(error))
            return
        if call is None:  # A notification with nowhere to go: logged only.
            self._record(now, command.reason, "notify", sent=False)
            return
        action = f"{call.domain}.{call.service}"
        if (call.domain, call.service) in FORBIDDEN_CALLS:
            raise ForbiddenActionError(f"Headroom never calls {action} (C4)")
        if dry_run and not isinstance(command, Notify):
            self._record(now, command.reason, action, sent=False, error="dry run", routine=routine)
            return
        try:
            await self.hass.services.async_call(call.domain, call.service, call.data, blocking=True)
        except Exception as error:
            # easee_hass refuses a limit it already holds (AttributeError), and pyeasee reports
            # success on a server error; the read-back (U4) decides either way, for every type.
            self._record(now, command.reason, action, sent=False, error=repr(error))
            return
        self._record(now, command.reason, action, sent=True, routine=routine)

    def _record(
        self,
        at: datetime,
        reason: str,
        action: str,
        *,
        sent: bool,
        error: str | None = None,
        routine: bool = False,
    ) -> None:
        entry = LogEntry(at, reason, action, sent, error)
        if routine and error in (None, "dry run"):
            # N4: a renewal every 10 minutes would leave room in the log for 16 hours only.
            self.last_renewal = entry
            _LOGGER.debug("%s", reason)
            return
        self.log.append(entry)
        if error and error != "dry run":
            _LOGGER.warning("%s (%s failed: %s)", reason, action, error)
        elif error == "dry run":
            _LOGGER.info("Dry run: %s (%s not sent)", reason, action)
        else:
            _LOGGER.info("%s", reason)
