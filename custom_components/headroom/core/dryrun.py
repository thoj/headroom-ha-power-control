"""N8: what the chargers would report in dry run, had they obeyed Headroom.

In dry run nothing reaches a charger, so it keeps reporting its own limit. Read as it is,
that looks like the limit never arriving (Headroom sends it again, U4) and like another
service changing it (O11): the real home, on 2026-12-15, logged the same reduction every
30 s and twice told the user about another service. Before each dry-run step, each charger
Headroom has sent a limit to is shown with that limit, and one it paused as waiting to
start, as an Easee is after a pause. Power and everything else stay as measured.
"""

from __future__ import annotations

from dataclasses import replace

from .model import ChargerStatus, Readings
from .state import ControlState


def as_obeyed(state: ControlState, readings: Readings) -> Readings:
    """The readings with each charger showing what Headroom last sent it."""
    chargers = {}
    for charger_id, real in readings.chargers.items():
        shown, cs = real, state.chargers.get(charger_id)
        if cs is not None and cs.last_sent_a is not None:
            shown = replace(shown, reported_limit_a=float(cs.last_sent_a))
        if cs is not None and cs.paused_by_us and shown.status is ChargerStatus.CHARGING:
            shown = replace(shown, status=ChargerStatus.CONNECTED)
        chargers[charger_id] = shown
    return replace(readings, chargers=chargers)
