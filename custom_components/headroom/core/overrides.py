"""The master switch and the per-charger overrides (K8, C18).

These are settings a user or an automation changes at any time, so they live in the state
and survive a restart (N3). Each function returns a changed copy and leaves the given state
alone (R4). The control step does the rest: it lets go of the chargers and circuits, and
takes them back.
"""

from __future__ import annotations

from .circuit import circuit_id_of
from .model import ControlConfig, ControlMode
from .state import ControlState


def set_enabled(config: ControlConfig, state: ControlState, on: bool) -> ControlState:
    """K8: the master switch. Off lets go of everything; on takes control back."""
    st = state.copy()
    if on and not st.enabled:
        for charger in config.chargers:
            if not st.charger(charger.id).excluded:
                _take_back(st, charger.id)
        for cst in st.circuits.values():
            cst.released = False
            cst.sent_a = None  # The safety net goes again at once.
    st.enabled = on
    return st


def set_charge_now(
    config: ControlConfig, state: ControlState, charger_id: str, on: bool
) -> ControlState:
    """C18: skip the not-before time and go first in the share, within the hour budget.

    It switches itself off when the cable is unplugged. A limits-only charger has no charge
    now: another service decides when it charges (O8).
    """
    charger = config.charger(charger_id)
    if on and charger.control_mode is ControlMode.LIMITS_ONLY:
        raise ValueError(f"{charger.name}: charge now does not apply in limits-only mode")
    st = state.copy()
    st.charger(charger_id).charge_now = on
    return st


def set_excluded(
    config: ControlConfig, state: ControlState, charger_id: str, on: bool
) -> ControlState:
    """C18: leave a charger alone and count its draw as house load, or take it back."""
    charger = config.charger(charger_id)  # Raises for an unknown charger.
    st = state.copy()
    cs = st.charger(charger_id)
    if cs.excluded and not on:
        _take_back(st, charger_id)
        cst = st.circuit(circuit_id_of(charger))
        if cst.released:
            cst.released = False
            cst.sent_a = None
    cs.excluded = on
    return st


def _take_back(st: ControlState, charger_id: str) -> None:
    cs = st.charger(charger_id)
    cs.released = False
    cs.last_sent_a, cs.resends = None, 0  # Its limit is sent again.
