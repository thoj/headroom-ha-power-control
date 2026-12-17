"""Easee circuits: the phases a charger runs on, and the circuit limit as a safety net.

The circuit dynamic limit does two jobs (U6). With a time to live it is the safety net: if
the addon stops renewing it, the circuit falls back to its offline limit (U7). And per
phase it selects the phases of switchable chargers: phases 2 and 3 at 0 A put the circuit
on 1 phase (C8). A charger alone on its own Easee circuit is treated as a circuit of one,
rated at its maximum current. A charger type with no circuit limit has no circuit (G5).

Phases in use follow what a charger reports where it can: power against its highest phase
current shows a car that charges on 1 phase only, even on a 3 phase charger (C6, C11).
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime, timedelta

from .const import ONE_PHASE_RATIO, PHASE_SEEN_MIN_W, TTL_RENEW_BEFORE
from .model import (
    ChargerConfig,
    ChargerReading,
    ControlConfig,
    PhaseMode,
    SetChargerPhaseMode,
    SetCircuitLimit,
    SetCircuitOfflineLimit,
    SetupCommand,
)
from .state import CircuitState

PHASE_VOLTAGE = 230.0
LONE_PREFIX = "charger:"


@dataclass(frozen=True)
class Circuit:
    """One Easee circuit and the chargers on it."""

    id: str
    name: str
    rating_a: int
    chargers: tuple[ChargerConfig, ...]

    @property
    def switchable(self) -> bool:
        return all(c.phase_mode is PhaseMode.SWITCHABLE for c in self.chargers)


def circuit_id_of(charger: ChargerConfig) -> str:
    """The circuit a charger is on: its configured one, or a circuit of its own."""
    return charger.circuit_id if charger.circuit_id is not None else LONE_PREFIX + charger.id


_last: tuple[ControlConfig, tuple[Circuit, ...]] | None = None


def circuits(config: ControlConfig) -> tuple[Circuit, ...]:
    """Every circuit with at least one charger, configured ones first.

    Kept for the last config seen: it rarely changes, and hashing it costs more than this.
    """
    global _last  # noqa: PLW0603 - a cache only; the result depends on config alone.
    if _last is not None and _last[0] is config:
        return _last[1]
    found = _circuits(config)
    _last = (config, found)
    return found


def _name(chargers: tuple[ChargerConfig, ...]) -> str:
    """A circuit is named after its chargers in the log: "Høyre and Venstre", not its id."""
    names = [c.name for c in chargers]
    return names[0] if len(names) == 1 else ", ".join(names[:-1]) + " and " + names[-1]


def _circuits(config: ControlConfig) -> tuple[Circuit, ...]:
    found = [
        Circuit(c.id, _name(config.chargers_on(c.id)), math.floor(c.rated_current_a + 1e-9), on)
        for c in config.circuits
        if (on := config.chargers_on(c.id))
    ]
    found += [  # G1: a charger type with no circuit limit has no circuit of its own.
        Circuit(circuit_id_of(c), c.name, c.max_current_a, (c,))
        for c in config.chargers
        if c.circuit_id is None and c.traits.circuit_limit
    ]
    return tuple(found)


def phases_seen(reading: ChargerReading) -> int | None:
    """Phases in use from power against the highest phase current, or None if unclear."""
    current = reading.current_a
    if current is None or current < 1.0 or reading.power_w < PHASE_SEEN_MIN_W:
        return None
    return 1 if reading.power_w / (current * PHASE_VOLTAGE) < ONE_PHASE_RATIO else 3


def phases_for(charger: ChargerConfig, circuit_phases: int, seen: int | None) -> int:
    """C6, C11: the phases a charger runs on now."""
    if charger.phase_mode is PhaseMode.ONE:
        return 1
    if charger.phase_mode is PhaseMode.SWITCHABLE and circuit_phases == 1:
        return 1
    return 1 if seen == 1 else 3  # A car that charges on 1 phase only.


def safety_currents(circuit: Circuit, phases: int) -> tuple[int, int, int]:
    """The circuit limit per phase: the rating, with phases 2 and 3 at 0 A on 1 phase."""
    rating = circuit.rating_a
    return (rating, 0, 0) if phases == 1 else (rating, rating, rating)


def offline_currents(config: ControlConfig, circuit: Circuit) -> tuple[int, int, int]:
    """U7: the safe current, by default the highest minimum current of its chargers."""
    amps = config.offline_limit_a
    if amps is None:
        amps = max(c.min_current_a for c in circuit.chargers)
    return (amps, amps, amps)


def _amps(currents: tuple[int, int, int]) -> str:
    return "/".join(str(a) for a in currents) + " A"


def _minutes(delta: timedelta) -> int:
    return int(delta.total_seconds() // 60)


# Switchable chargers are set to the charger's automatic mode (Easee's auto_phase, C8).
_PHASE_WORDS = {PhaseMode.ONE: "1 phase", PhaseMode.THREE: "3 phase", PhaseMode.SWITCHABLE: "auto"}


def setup_commands(config: ControlConfig) -> tuple[SetupCommand, ...]:
    """What is sent once, at setup: phase modes (C7) and offline limits (U7, C20)."""
    commands: list[SetupCommand] = [
        SetChargerPhaseMode(
            c.id, c.phase_mode, f"{c.name}: phase mode set to {_PHASE_WORDS[c.phase_mode]}"
        )
        for c in config.chargers
        if c.traits.sets_phase_mode
    ]
    if config.safety_net:
        for circuit in circuits(config):
            currents = offline_currents(config, circuit)
            commands.append(
                SetCircuitOfflineLimit(
                    circuit.id,
                    circuit.chargers[0].id,
                    currents,
                    f"{circuit.name}: offline limit set to {_amps(currents)}",
                )
            )
    return tuple(commands)


def renew_after(ttl: timedelta) -> timedelta:
    """U8: how old a safety net may get before it is renewed."""
    return ttl - min(TTL_RENEW_BEFORE, ttl / 3)


def _renew_age(config: ControlConfig) -> timedelta:
    """U8 in real time: the renewal age, scaled with a short window (N9)."""
    return renew_after(config.circuit_ttl) * (config.ttl_minute / timedelta(minutes=1))


def circuit_command(
    config: ControlConfig,
    circuit: Circuit,
    cst: CircuitState,
    now: datetime,
    charger_id: str,
    phase_reason: str | None = None,
) -> SetCircuitLimit | None:
    """The circuit limit to send now, if any, and book it as sent.

    With the safety net on (U6, U8): when the value changes, when it was never sent, when
    a restart reset it (U9), and to renew the time to live before it runs out. With it off
    (U10), only to move a switchable circuit between phases, with no time to live.
    """
    want = safety_currents(circuit, cst.phases)
    net = config.safety_net
    ttl = _minutes(config.circuit_ttl) if net else 0
    routine = False
    if phase_reason is not None:
        reason = phase_reason
    elif cst.resend_reason is not None and (net or cst.sent_a is not None):
        reason = f"Circuit limit for {circuit.name} sent again: {cst.resend_reason}"
    elif cst.sent_a is None and (net or cst.phases == 1):
        reason = f"Safety net set for {circuit.name}: {_amps(want)} for {ttl} min"
    elif cst.sent_a is not None and cst.sent_a != want:
        reason = f"Circuit limit for {circuit.name} set to {_amps(want)}"
    elif net and cst.sent_at is not None and now - cst.sent_at >= _renew_age(config):
        reason = f"Safety net renewed for {circuit.name}: {_amps(want)} for {ttl} min"  # U8
        routine = True
    else:
        cst.resend_reason = None
        return None
    if not net and want == (circuit.rating_a,) * 3 and cst.sent_a is None:
        cst.resend_reason = None
        return None  # U10: a circuit never moved to 1 phase needs nothing.
    cst.sent_a, cst.sent_at, cst.resend_reason = want, now, None
    return SetCircuitLimit(circuit.id, charger_id, want, ttl, reason, routine=routine)
