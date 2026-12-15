"""A simulated generic charger: its current is a number entity, a switch pauses it (G2, G3).

The car and the power drawn behave as in the simulated Easee charger. What differs is the
control: ``number.set_value`` sets the limit, which the number refuses outside its range,
and ``switch.turn_off`` and ``turn_on`` stop and allow charging. A resume, an unplug or a
restart leaves the number as it is. With no status entity the charger can only tell
whether it draws power, as Headroom's generic type reads it then.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime, timedelta

from custom_components.headroom.chargers.calls import ServiceCall
from custom_components.headroom.core.const import NOT_DRAWING_W
from custom_components.headroom.core.model import ChargerReading, ChargerStatus

from .easee import ForbiddenActionError, SimEaseeCharger


@dataclass
class SimNumberCharger(SimEaseeCharger):
    """One simulated charger driven by a number entity and, optionally, a switch."""

    number_min_a: int = 6
    has_switch: bool = True
    reports_status: bool = True

    def __post_init__(self) -> None:
        self.dynamic_limit_a = self.hardware_max_a  # A number always holds a value.
        self.reports_current = False

    @property
    def limit_entity(self) -> str:
        return f"number.{self.id}_limit"

    @property
    def switch_entity(self) -> str | None:
        return f"switch.{self.id}_charging" if self.has_switch else None

    def call_service(self, call: ServiceCall, now: datetime) -> None:
        """Receive an action call, as Home Assistant's number and switch actions would."""
        entity = call.data.get("entity_id")
        if call.domain == "easee":
            raise ForbiddenActionError(f"easee.{call.service} sent to a generic charger")
        if (call.domain, call.service) == ("number", "set_value") and entity == self.limit_entity:
            value = float(call.data["value"])
            if not self.number_min_a <= value <= self.hardware_max_a:
                raise ValueError(f"{value} is outside the number's range")
        elif not (
            call.domain == "switch"
            and call.service in ("turn_on", "turn_off")
            and entity is not None
            and entity == self.switch_entity
        ):
            raise ValueError(f"unknown action {call.domain}.{call.service} for {entity}")
        if self.offline(now):
            return
        self.calls.append((now, call))
        self._pending.append((now + self.apply_delay, call))

    def apply_due(self, now: datetime) -> None:
        due = [c for at, c in self._pending if at <= now]
        self._pending = [(at, c) for at, c in self._pending if at > now]
        for call in due:
            if call.domain == "number":
                self.dynamic_limit_a = math.floor(float(call.data["value"]))
            else:
                self.paused = call.service == "turn_off"

    def restart(self, now: datetime, down_for: timedelta) -> None:
        self.offline_until = now + down_for
        self._pending.clear()

    def unplug(self) -> None:
        self.car = None

    def reading(self) -> ChargerReading:
        if self._offline_now:
            return ChargerReading(status=ChargerStatus.UNAVAILABLE, online=False)
        power_w = self.power_w()
        status = self.status()
        if not self.reports_status:
            drawing = power_w >= NOT_DRAWING_W
            status = ChargerStatus.CHARGING if drawing else ChargerStatus.CONNECTED
        return ChargerReading(
            status=status, power_w=power_w, reported_limit_a=float(self.dynamic_limit_a or 0)
        )
