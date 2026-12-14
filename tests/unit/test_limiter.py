from __future__ import annotations

from datetime import timedelta

from custom_components.headroom.core.limiter import (
    awaiting_readback,
    differs_from_reported,
    interval_elapsed,
    may_send,
)

from .helpers import T0

S30 = timedelta(seconds=30)


def _may(**kwargs: object) -> bool:
    args: dict[str, object] = {
        "target_a": 10,
        "reported_limit_a": 16.0,
        "last_sent_a": None,
        "last_sent_at": None,
        "now": T0,
        "min_interval": S30,
        "readback_wait": S30,
        "urgent": False,
    }
    args.update(kwargs)
    return may_send(**args)  # type: ignore[arg-type]


def test_U1_send_only_when_whole_ampere_value_differs() -> None:
    assert not differs_from_reported(10, 10.0)
    assert not differs_from_reported(10, 10.7)  # Easee rounds down.
    assert differs_from_reported(10, 11.0)
    assert differs_from_reported(10, None)
    assert not _may(target_a=16)


def test_U2_minimum_time_between_updates() -> None:
    assert interval_elapsed(None, T0, S30)
    assert not interval_elapsed(T0 - timedelta(seconds=29), T0, S30)
    assert interval_elapsed(T0 - S30, T0, S30)
    assert not _may(last_sent_at=T0 - timedelta(seconds=10), last_sent_a=12)


def test_U3_reduction_bypasses_interval() -> None:
    assert _may(last_sent_at=T0 - timedelta(seconds=10), last_sent_a=12, urgent=True)


def test_U4_value_just_sent_is_not_repeated_before_readback() -> None:
    assert awaiting_readback(10, 10, T0 - timedelta(seconds=10), T0, S30)
    assert not awaiting_readback(10, 10, T0 - S30, T0, S30)
    assert not awaiting_readback(10, 9, T0 - timedelta(seconds=10), T0, S30)
    assert not _may(last_sent_a=10, last_sent_at=T0 - timedelta(seconds=10), urgent=True)
    assert _may(last_sent_a=10, last_sent_at=T0 - timedelta(seconds=31))
