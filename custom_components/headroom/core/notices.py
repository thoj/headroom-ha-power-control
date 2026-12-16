"""Telling the user when a charger in full control is held back by something else (C19, S13).

On the real home, 2026-12-15, Venstre had Easee smart charging on and offered the Tesla 0 A
all night ("limited by charger max limit") while Headroom allowed 6 to 20 A. Headroom said
nothing until 05:49, when even 20 A could no longer reach 80 % by 07:00. Both notices below
would have come before midnight.
"""

from __future__ import annotations

from datetime import datetime, timedelta

from .const import NOT_DRAWING_W
from .model import CarView, ChargerStatus, Command, ControlMode, Notify
from .plan import Plan

# S13: how long a car that needs energy may sit connected and not charging, while Headroom
# allows it, before the user is told. Longer than a car's own short stops (Høyre's car
# stopped for about 6 s at a time, probe 0.0.6) and the 2 minutes of C16.
NOT_CHARGING_NOTICE = timedelta(minutes=15)


def _readable(reason: str) -> str:
    """Easee's limited_by_charger_max_limit as "limited by charger max limit"."""
    return reason.replace("_", " ").strip()


def notice_not_charging(
    plans: list[Plan], cars: dict[str, CarView], now: datetime, commands: list[Command]
) -> None:
    """S13: a car that needs energy is connected, Headroom allows charging, and nothing flows.

    Only in full control, where Headroom decides when the car charges; in limits-only mode
    the other service holding it back is expected (O4). Told once per stop.
    """
    for plan in plans:
        charger, reading, cs = plan.charger, plan.reading, plan.cs
        view = cars.get(plan.car.id) if plan.car is not None else None
        held_back = (
            charger.control_mode is ControlMode.FULL
            and plan.car is not None
            and view is not None
            and view.energy_needed_kwh > 0
            and reading.status is ChargerStatus.CONNECTED
            and reading.power_w < NOT_DRAWING_W
            and not cs.paused_by_us
        )
        if not held_back:
            cs.held_back_since, cs.held_back_noticed = None, False
            continue
        cs.held_back_since = cs.held_back_since or now
        if cs.held_back_noticed or now - cs.held_back_since < NOT_CHARGING_NOTICE:
            continue
        cs.held_back_noticed = True
        assert plan.car is not None and view is not None
        car = plan.car.name
        by = f" by {view.ready_by:%H:%M}" if view.ready_by is not None else ""
        text = (
            f"{charger.name} is not charging {car} although Headroom allows it: {car} needs "
            f"{view.energy_needed_kwh:.1f} kWh more{by}."
        )
        if reading.reason:
            text += f" {charger.name} reports: {_readable(reading.reason)}."
        if reading.smart_charging:
            text += " Its smart charging is on."
        text += " Check its smart charging, schedule and maximum current in the charger's app."
        commands.append(Notify(text))


def notice_smart_charging(plans: list[Plan], commands: list[Command]) -> None:
    """C19: Easee smart charging is on for a charger in full control. Told once while it is on.

    Smart charging (with Tibber as operator on the real home) starts, stops and limits the
    charger by itself, against Headroom. In limits-only mode that is the point (O9).
    """
    for plan in plans:
        charger, reading, cs = plan.charger, plan.reading, plan.cs
        on = charger.control_mode is ControlMode.FULL and reading.smart_charging is True
        if not on:
            if reading.smart_charging is False:
                cs.smart_charging_noticed = False
            continue
        if cs.smart_charging_noticed:
            continue
        cs.smart_charging_noticed = True
        commands.append(
            Notify(
                f"Smart charging is on for {charger.name}. It can stop the car and change the "
                "limits Headroom sets. Turn it off in the Easee or Tibber app, or set "
                f"{charger.name} to Limits only to let that service decide when to charge."
            )
        )
