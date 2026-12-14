"""Sharing power between chargers (C12 to C15, circuit rating)."""

from __future__ import annotations

from custom_components.headroom.core.allocate import Claim, allocate

W3 = 398.0  # 3 phase at 230 V
W1 = 230.0


def claim(cid: str, rank: int = 1, *, order: int = 0, **kwargs: object) -> Claim:
    values: dict[str, object] = {"w_per_a": W3, "min_a": 6, "max_a": 16, "circuit_id": None}
    values.update(kwargs)
    return Claim(cid, (1, rank), order, **values)  # type: ignore[arg-type]


def test_C13_best_rank_is_filled_to_its_maximum_first() -> None:
    shares = allocate([claim("a", 1), claim("b", 2, order=1)], 30 * W3, {})
    assert shares == {"a": 16, "b": 14}


def test_C13_what_is_left_goes_to_the_next_rank() -> None:
    shares = allocate([claim("a", 1, max_a=10), claim("b", 2, order=1)], 30 * W3, {})
    assert shares == {"a": 10, "b": 16}


def test_C14_lowest_rank_loses_its_minimum_first() -> None:
    shares = allocate([claim("a", 1), claim("b", 2, order=1)], 11 * W3, {})
    assert shares == {"a": 11, "b": 0}


def test_C14_every_minimum_is_kept_before_extras() -> None:
    shares = allocate([claim("a", 1), claim("b", 2, order=1)], 14 * W3, {})
    assert shares == {"a": 8, "b": 6}


def test_C12_a_minimum_that_does_not_fit_gives_zero() -> None:
    assert allocate([claim("a", min_a=8)], 7.9 * W3, {}) == {"a": 0}


def test_C15_equal_rank_splits_evenly() -> None:
    shares = allocate([claim("a"), claim("b", order=1)], 21 * W3, {})
    assert shares == {"a": 11, "b": 10}


def test_C15_equal_rank_splits_power_not_amperes() -> None:
    # A 1-phase charger needs more amperes for the same power.
    shares = allocate([claim("a"), claim("b", order=1, w_per_a=W1, max_a=32)], 5000, {})
    assert abs(shares["a"] * W3 - shares["b"] * W1) <= W3


def test_C15_capped_member_leaves_the_rest_to_the_others() -> None:
    shares = allocate([claim("a", max_a=8), claim("b", order=1)], 30 * W3, {})
    assert shares == {"a": 8, "b": 16}


def test_C21_circuit_rating_caps_the_chargers_on_it() -> None:
    claims = [claim("a", 1, circuit_id="c"), claim("b", 2, order=1, circuit_id="c")]
    assert allocate(claims, 40 * W3, {"c": 20.0}) == {"a": 14, "b": 6}


def test_circuit_rating_does_not_touch_other_chargers() -> None:
    claims = [claim("a", circuit_id="c"), claim("b", order=1)]
    assert allocate(claims, 40 * W3, {"c": 10.0}) == {"a": 10, "b": 16}


def test_circuit_too_small_for_two_minimums_pauses_the_lower_rank() -> None:
    claims = [claim("a", 1, circuit_id="c"), claim("b", 2, order=1, circuit_id="c")]
    assert allocate(claims, 40 * W3, {"c": 10.0}) == {"a": 10, "b": 0}


def test_order_breaks_ties_within_a_rank() -> None:
    shares = allocate([claim("b", order=1), claim("a", order=0)], 6 * W3, {})
    assert shares == {"a": 6, "b": 0}


def test_nothing_available_gives_nothing() -> None:
    assert allocate([claim("a")], -500, {}) == {"a": 0}
    assert allocate([], 5000, {}) == {}
