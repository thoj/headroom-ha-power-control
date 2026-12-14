"""Update limiter: when a new limit may be sent to a charger (U1 to U4)."""

from __future__ import annotations

from datetime import datetime, timedelta

from .charger import current_limit_a


def differs_from_reported(target_a: int, reported_limit_a: float | None) -> bool:
    """U1: send only when the whole-ampere value differs from the limit the charger reports."""
    if reported_limit_a is None:
        return True
    return target_a != current_limit_a(reported_limit_a)


def interval_elapsed(last_sent_at: datetime | None, now: datetime, interval: timedelta) -> bool:
    """U2: the minimum time between updates to one charger has passed."""
    return last_sent_at is None or now - last_sent_at >= interval


def awaiting_readback(
    target_a: int,
    last_sent_a: int | None,
    last_sent_at: datetime | None,
    now: datetime,
    wait: timedelta,
) -> bool:
    """U4: the same value was just sent and the charger may not report it yet."""
    return last_sent_a == target_a and last_sent_at is not None and now - last_sent_at < wait


def may_send(
    *,
    target_a: int,
    reported_limit_a: float | None,
    last_sent_a: int | None,
    last_sent_at: datetime | None,
    now: datetime,
    min_interval: timedelta,
    readback_wait: timedelta,
    urgent: bool,
) -> bool:
    """Whether a limit may go out now.

    U1: only a changed value. U2: not sooner than the minimum interval.
    U3: a reduction needed to stay under the budget skips the interval.
    U4: a value just sent is not repeated before the charger had time to report it.
    """
    if not differs_from_reported(target_a, reported_limit_a):
        return False
    if awaiting_readback(target_a, last_sent_a, last_sent_at, now, readback_wait):
        return False
    return urgent or interval_elapsed(last_sent_at, now, min_interval)
