"""What a charger type's actions module provides, with no Home Assistant imports."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Protocol

from ..core.model import ChargerTraits, Command

# C4: the Easee integration warns against automated use of these. Headroom never calls them.
FORBIDDEN_CALLS = frozenset(
    {("easee", "set_charger_max_limit"), ("easee", "set_circuit_max_limit")}
)


@dataclass(frozen=True)
class ServiceCall:
    """One Home Assistant action call: ``domain.service`` with its data."""

    domain: str
    service: str
    data: dict[str, Any] = field(default_factory=dict)


class ChargerActions(Protocol):
    """The write side of one charger: what it can do, and the call for each command."""

    @property
    def traits(self) -> ChargerTraits: ...

    def call(self, command: Command) -> ServiceCall:
        """The action for a charger or setup command. Raises LookupError if it cannot be sent."""
        ...
