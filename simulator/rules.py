"""Rules checked on every tick of every run (docs/Simulation.md, "Rules checked on every tick").

Step 1 checks the rules that apply to chargers in full control. Rules about loads,
thermostats, phases and limits-only mode are added with those features in step 2.
A run stops at the first broken rule.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from custom_components.headroom.core.charger import current_limit_a
from custom_components.headroom.core.model import (
    ChargerCommand,
    ChargerReading,
    Command,
    ControlConfig,
    Notify,
    PauseCharger,
    SetChargerLimit,
)

# The controller needs a tick or two to see a new peak and the charger a few seconds to
# act on it. Being over budget with a charger above minimum for longer than this is a fault.
REACTION_ALLOWANCE = timedelta(seconds=30)


class RuleViolationError(AssertionError):
    """A rule broke. The message carries the time and what was going on."""


@dataclass
class RuleChecker:
    config: ControlConfig
    tick: timedelta
    _last_update: dict[str, datetime] = field(default_factory=dict)
    _over_with_room: timedelta = timedelta(0)

    def check_commands(
        self,
        now: datetime,
        commands: Sequence[Command],
        readings: Mapping[str, ChargerReading],
    ) -> None:
        """Rules about the commands sent in one step."""
        by_charger: dict[str, list[ChargerCommand]] = {}
        for command in commands:
            if not command.reason.strip():
                raise RuleViolationError(f"{now}: command without a reason: {command!r}")
            if not isinstance(command, Notify):
                by_charger.setdefault(command.charger_id, []).append(command)

        for charger_id, sent in by_charger.items():
            charger = self.config.charger(charger_id)
            reading = readings.get(charger_id)
            budget_reduction = any(
                isinstance(c, PauseCharger) or (isinstance(c, SetChargerLimit) and c.urgent)
                for c in sent
            )
            for command in sent:
                if not isinstance(command, SetChargerLimit):
                    continue
                if not charger.min_current_a <= command.current_a <= charger.max_current_a:
                    raise RuleViolationError(
                        f"{now}: {charger.name} limit {command.current_a} A is outside "
                        f"{charger.min_current_a} to {charger.max_current_a} A"
                    )
                reported = reading.reported_limit_a if reading else None
                if reported is not None and command.current_a == current_limit_a(reported):
                    raise RuleViolationError(
                        f"{now}: {charger.name} sent {command.current_a} A, which it already "
                        f"reports"
                    )
            last = self._last_update.get(charger_id)
            if (
                last is not None
                and now - last < self.config.min_update_interval
                and not budget_reduction
            ):
                raise RuleViolationError(
                    f"{now}: {charger.name} updated {now - last} after the last update, "
                    f"sooner than {self.config.min_update_interval}: {sent!r}"
                )
            self._last_update[charger_id] = now

    def check_tick(
        self,
        now: datetime,
        *,
        true_projected_kwh: float,
        charger_currents: Mapping[str, int],
    ) -> None:
        """Track time spent over budget while a charger still ran above its minimum."""
        above_min = any(
            current > self.config.charger(cid).min_current_a
            for cid, current in charger_currents.items()
        )
        if true_projected_kwh > self.config.budget.hour_budget_kwh and above_min:
            self._over_with_room += self.tick

    def window_ended(self, start: datetime, total_kwh: float) -> None:
        """No hour ends over budget while a charger was still above its minimum."""
        over_with_room = self._over_with_room
        self._over_with_room = timedelta(0)
        budget = self.config.budget.hour_budget_kwh
        if total_kwh > budget + 1e-6 and over_with_room > REACTION_ALLOWANCE:
            raise RuleViolationError(
                f"window from {start} ended at {total_kwh:.3f} kWh, over the budget of "
                f"{budget:.1f}, with a charger above its minimum for {over_with_room}"
            )
