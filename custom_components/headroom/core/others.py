"""Limit changes Headroom did not make: logged, told from its own, and noticed (O10 to O12)."""

from __future__ import annotations

from datetime import datetime

from .charger import current_limit_a
from .const import (
    FOREIGN_CHANGE_PERIOD,
    FOREIGN_CHANGES,
    LIMIT_LOG_KEPT,
    MAX_RESENDS,
    OWN_CHANGE_WINDOW,
)
from .model import (
    ChargerConfig,
    ChargerReading,
    Command,
    ControlConfig,
    ControlMode,
    Notify,
    PauseCharger,
    Readings,
    ResumeCharger,
    SetChargerLimit,
    Stop,
)
from .state import ChargerState, ControlState, LimitChange


def log_limit_changes(
    config: ControlConfig,
    st: ControlState,
    readings: Readings,
    managed: dict[str, ChargerReading],
    now: datetime,
) -> None:
    """O12: log each change of a managed charger's reported limit that the addon did not make.

    A change is the addon's own when it comes within OWN_CHANGE_WINDOW of the addon's last
    command to the charger and lands on a value that command explains: the limit it sent, 0 A
    after a pause or 32 A after a resume (C5). Unknown values are no change.
    """
    for charger in config.chargers:
        cs = st.charger(charger.id)
        reading = managed.get(charger.id)
        if reading is None or reading.reported_limit_a is None:
            cs.last_reported_a = None  # Not managed now, or unknown: start again from here.
            continue
        now_a = current_limit_a(reading.reported_limit_a)
        before, cs.last_reported_a = cs.last_reported_a, now_a
        if before is None or before == now_a:
            continue
        since = None if cs.last_command_at is None else now - cs.last_command_at
        if since is not None and since <= OWN_CHANGE_WINDOW and now_a in cs.expected_a:
            continue
        change = LimitChange(
            at=now,
            from_a=before,
            to_a=now_a,
            sent_a=cs.last_sent_a,
            status=reading.status.value,
            since_command_s=None if since is None else round(since.total_seconds(), 1),
            last_command=cs.last_command,
        )
        cs.limit_changes = (*cs.limit_changes, change)[-LIMIT_LOG_KEPT:]


def note_commands(
    config: ControlConfig, st: ControlState, commands: list[Command], now: datetime
) -> None:
    """O12: remember the addon's last command to each charger and the values it explains."""
    traits = {c.id: c.traits for c in config.chargers}
    explained: dict[str, list[int]] = {}
    last: dict[str, str] = {}
    for command in commands:
        if not isinstance(command, SetChargerLimit | PauseCharger | ResumeCharger):
            continue
        values = explained.setdefault(command.charger_id, [])
        trait = traits.get(command.charger_id)
        if isinstance(command, SetChargerLimit):
            values.append(command.current_a)
            last[command.charger_id] = f"limit {command.current_a} A"
        elif isinstance(command, PauseCharger):
            if trait is not None and trait.limit_while_paused_a is not None:
                values.append(trait.limit_while_paused_a)
            last[command.charger_id] = "pause"
        else:
            if trait is not None and trait.limit_after_resume_a is not None:
                values.append(trait.limit_after_resume_a)
            last[command.charger_id] = "resume"
    for charger_id, values in explained.items():
        cs = st.charger(charger_id)
        cs.expected_a = tuple(values)
        cs.last_command, cs.last_command_at = last[charger_id], now


def notice_other_service(
    charger: ChargerConfig,
    reading: ChargerReading,
    cs: ChargerState,
    now: datetime,
    commands: list[Command],
) -> None:
    """O11: the reported limit keeps moving away from the one sent, so someone else sets it.

    A change counts when the charger had reported the addon's limit and then reports
    another while the addon sent nothing new. Three in an hour, or giving up on re-sending
    (U4), tell the user once.
    """
    sent, reported = cs.last_sent_a, reading.reported_limit_a
    if cs.paused_by_us and charger.stop is Stop.PAUSE:
        cs.seen_matching_a = None  # Easee's pause sets 0 A and its resume 32 A (C5).
        return
    if sent is None or reported is None:
        return
    now_a = current_limit_a(reported)
    if now_a == sent:
        cs.seen_matching_a = sent
        return
    if cs.seen_matching_a == sent:  # It had our value and lost it.
        cs.seen_matching_a = None
        stopped = charger.control_mode is ControlMode.LIMITS_ONLY and now_a < charger.min_current_a
        if stopped:  # In limits-only mode the other service stops charging this way (O4).
            return
        if cs.foreign_since is None or now - cs.foreign_since > FOREIGN_CHANGE_PERIOD:
            cs.foreign_since, cs.foreign_changes = now, 0
        cs.foreign_changes += 1
    gave_up = cs.resends >= MAX_RESENDS
    if (gave_up or cs.foreign_changes >= FOREIGN_CHANGES) and not cs.other_service_noticed:
        cs.other_service_noticed = True
        commands.append(
            Notify(
                f"Another service keeps changing the limit of {charger.name}: Headroom set "
                f"{sent} A, the charger reports {now_a} A. Turn off load balancing in the "
                "other service (O10)."
            )
        )
