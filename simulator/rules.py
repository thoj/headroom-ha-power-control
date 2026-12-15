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
    PauseCharger,
    ResumeCharger,
    SetChargerLimit,
    SetCircuitLimit,
    Stop,
)

from .loads import SimSwitch, SimThermostat

# The controller needs a tick or two to see a new peak and the charger a few seconds to
# act on it. Being over budget with a charger above minimum for longer than this is a fault.
REACTION_ALLOWANCE = timedelta(seconds=30)
PHASE_GAP = timedelta(minutes=10)  # C10
# Short stretches over budget, one per jump in house load, may add up to this in an hour.
MANY_SHORT_STRETCHES = timedelta(minutes=2)


class RuleViolationError(AssertionError):
    """A rule broke. The message carries the time and what was going on."""


@dataclass
class RuleChecker:
    config: ControlConfig
    tick: timedelta
    _last_update: dict[str, datetime] = field(default_factory=dict)
    _over_with_room: timedelta = timedelta(0)  # Beyond the reaction allowance of each stretch.
    _over_total: timedelta = timedelta(0)  # All of it, to catch many short stretches.
    _over_streak: timedelta = timedelta(0)
    budget_kwh: float = 0.0  # The true budget of this window, set as it starts (B5, B8).
    uncontrolled: bool = False  # K8: the master switch was off at some point this window.

    def __post_init__(self) -> None:
        self.budget_kwh = self.config.budget.hour_budget_kwh

    _cold_since: dict[str, datetime] = field(default_factory=dict)
    _unavailable_at: dict[str, datetime] = field(default_factory=dict)
    _stopped_at: datetime | None = None
    _circuit_last: dict[str, tuple[tuple[int, int, int], datetime, datetime | None, int]] = field(
        default_factory=dict
    )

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
            if isinstance(command, SetChargerLimit | PauseCharger | ResumeCharger):
                by_charger.setdefault(command.charger_id, []).append(command)
            if isinstance(command, SetCircuitLimit):
                self._check_circuit(now, command)

        for charger_id, sent in by_charger.items():
            charger = self.config.charger(charger_id)
            reading = readings.get(charger_id)
            pauses = charger.stop is Stop.PAUSE
            if not pauses and any(isinstance(c, PauseCharger | ResumeCharger) for c in sent):
                raise RuleViolationError(  # O2, G4
                    f"{now}: pause or resume sent to {charger.name}, which is in limits-only "
                    "mode or cannot be paused"
                )
            budget_reduction = any(
                isinstance(c, PauseCharger) or (isinstance(c, SetChargerLimit) and c.urgent)
                for c in sent
            )
            for command in sent:
                if not isinstance(command, SetChargerLimit):
                    continue
                zero = charger.stop is Stop.ZERO and command.current_a == 0  # O6, G4
                if (
                    not zero
                    and not charger.min_current_a <= command.current_a <= charger.max_current_a
                ):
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
        sheddable_on: bool = False,
    ) -> None:
        """Track time over budget while a charger ran above its minimum or a load was still on."""
        above_min = any(
            current > self.config.charger(cid).min_current_a
            for cid, current in charger_currents.items()
        )
        room = above_min or sheddable_on
        if true_projected_kwh > self.budget_kwh and room:
            # Each step reacts to the meter it saw, so every jump in house load leaves one
            # stretch of a tick or two over; only a stretch longer than that is a fault.
            self._over_streak += self.tick
            self._over_total += self.tick
            if self._over_streak > REACTION_ALLOWANCE:
                self._over_with_room += self.tick
        else:
            self._over_streak = timedelta(0)

    def _check_circuit(self, now: datetime, command: SetCircuitLimit) -> None:
        """C10, U6, U8: phase changes, time to live, and repeats of the same value."""
        currents = command.currents_a
        if any(not 0 <= a <= 40 for a in currents):
            raise RuleViolationError(f"{now}: circuit limit {currents} outside 0 to 40 A")
        released = "released at" in command.reason  # K8, C18: let go of, on purpose.
        if self.config.safety_net and command.ttl_minutes <= 0 and not released:
            raise RuleViolationError(f"{now}: safety net sent with no time to live")
        phases = 1 if min(currents[1], currents[2]) < 6 else 3
        last = self._circuit_last.get(command.circuit_id)
        if last is not None:
            last_currents, last_at, last_phase_change, last_ttl = last
            last_phases = 1 if min(last_currents[1], last_currents[2]) < 6 else 3
            if phases != last_phases:
                gap_kept = last_phase_change is None or now - last_phase_change >= PHASE_GAP
                if not gap_kept and not released:  # C10; letting go is the user's own act.
                    raise RuleViolationError(
                        f"{now}: {command.circuit_id} changed phase again within {PHASE_GAP}"
                    )
                last_phase_change = now
            elif (
                currents == last_currents
                and last_ttl == command.ttl_minutes  # A safety net after a release is new.
                and now - last_at < self.config.ttl_minute * command.ttl_minutes / 2  # U8
                and "sent again" not in command.reason
            ):
                raise RuleViolationError(
                    f"{now}: {command.circuit_id} sent {currents} again after {now - last_at}, "
                    "too soon for a renewal"
                )
        else:
            last_phase_change = None
        self._circuit_last[command.circuit_id] = (
            currents,
            now,
            last_phase_change,
            command.ttl_minutes,
        )

    def check_shed(
        self,
        now: datetime,
        switches: Mapping[str, SimSwitch],
        thermostats: Mapping[str, SimThermostat],
        *,
        stopped: bool = False,
    ) -> None:
        """Loads and thermostats: maximum off and down times, and the room floor (L5, T7, T8).

        Nothing can be sent while Home Assistant is stopped, so each limit allows for that.
        """
        if stopped:
            self._stopped_at = now
        if self._stopped_at is not None and now - self._stopped_at <= REACTION_ALLOWANCE:
            return
        for load in self.config.loads:
            switch = switches[load.id]
            if switch.reading(now).is_on is None:
                self._unavailable_at[load.id] = now  # L9: nothing can be done until it is back.
            seen = self._unavailable_at.get(load.id)
            if seen is not None and now - seen <= REACTION_ALLOWANCE:
                continue
            if (
                switch.off_by == "addon"
                and switch.off_since is not None
                and now - switch.off_since > load.max_off + REACTION_ALLOWANCE
            ):
                raise RuleViolationError(
                    f"{now}: {load.name} off since {switch.off_since}, longer than {load.max_off}"
                )
        for cfg in self.config.thermostats:
            room = thermostats[cfg.id]
            if not room.reading(now).available or room.hvac_mode != "heat":
                self._unavailable_at[cfg.id] = now
            seen = self._unavailable_at.get(cfg.id)
            if seen is not None and now - seen <= REACTION_ALLOWANCE:
                continue
            since = room.down_by_addon_since
            if since is not None and now - since > cfg.max_down + REACTION_ALLOWANCE:
                raise RuleViolationError(
                    f"{now}: {cfg.name} turned down since {since}, longer than {cfg.max_down}"
                )
            if since is not None and round(room.room_c, 1) < cfg.lowest_room_c:
                cold = self._cold_since.setdefault(cfg.id, now)
                if now - cold > REACTION_ALLOWANCE:
                    raise RuleViolationError(
                        f"{now}: {cfg.name} still turned down with the room at "
                        f"{room.room_c:.1f} °C, below {cfg.lowest_room_c:.1f}"
                    )
            else:
                self._cold_since.pop(cfg.id, None)

    def window_ended(self, start: datetime, total_kwh: float) -> None:
        """No hour ends over budget while a charger was above its minimum or a load still on."""
        over_with_room, over_total = self._over_with_room, self._over_total
        self._over_with_room = self._over_total = timedelta(0)
        if self.uncontrolled:
            self.uncontrolled = False
            return  # K8: with the master switch off the house is on its own.
        budget = self.budget_kwh
        too_long = over_with_room > timedelta(0) or over_total > MANY_SHORT_STRETCHES
        if total_kwh > budget + 1e-6 and too_long:
            raise RuleViolationError(
                f"window from {start} ended at {total_kwh:.3f} kWh, over the budget of "
                f"{budget:.1f}, with a charger above its minimum or a load on for "
                f"{over_with_room}"
            )
