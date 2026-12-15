"""The generic type (G2, G5): a writable number sets the current, a switch pauses it.

No Home Assistant imports, so the simulator sends the same calls. The number is a
``number`` or ``input_number`` entity in amperes; the optional switch is a ``switch`` or
``input_boolean`` that allows charging while on. There is no circuit limit and no phase
mode setting, and a resume or a pause leaves the number as it is.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from ..const import CONF_LIMIT_ENTITY, CONF_SWITCH_ENTITY, CONF_ZERO_STOPS
from ..core.model import ChargerTraits, Command, PauseCharger, ResumeCharger, SetChargerLimit
from .calls import ServiceCall


def generic_traits(data: Mapping[str, Any]) -> ChargerTraits:
    """G4, G5: it pauses with its switch, if any, and stops at 0 A if its number goes there."""
    return ChargerTraits(
        can_pause=bool(data.get(CONF_SWITCH_ENTITY)),
        zero_stops=bool(data.get(CONF_ZERO_STOPS, False)),
        limit_after_resume_a=None,
        limit_while_paused_a=None,
        circuit_limit=False,
        sets_phase_mode=False,
    )


def _domain(entity_id: str) -> str:
    return entity_id.partition(".")[0]


@dataclass(frozen=True)
class GenericActions:
    """The write side of one generic charger."""

    limit_entity: str
    switch_entity: str | None
    traits: ChargerTraits

    @classmethod
    def from_data(cls, data: Mapping[str, Any]) -> GenericActions:
        switch = data.get(CONF_SWITCH_ENTITY)
        return cls(
            str(data[CONF_LIMIT_ENTITY]), str(switch) if switch else None, generic_traits(data)
        )

    def call(self, command: Command) -> ServiceCall:
        match command:
            case SetChargerLimit(current_a=current):
                entity = self.limit_entity
                return ServiceCall(
                    _domain(entity), "set_value", {"entity_id": entity, "value": current}
                )
            case PauseCharger() | ResumeCharger() if self.switch_entity:
                service = "turn_off" if isinstance(command, PauseCharger) else "turn_on"
                entity = self.switch_entity
                return ServiceCall(_domain(entity), service, {"entity_id": entity})
        raise LookupError(f"a generic charger has no action for {type(command).__name__}")
