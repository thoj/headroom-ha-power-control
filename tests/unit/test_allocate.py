"""Sharing power between chargers (C12 to C15, circuit rating)."""

from __future__ import annotations

from custom_components.headroom.core.allocate import AT_RISK_GROUP, Block, Claim, allocate, share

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


# ------------------------------------------------------- loads and thermostats


def blocks(*items: tuple[str, int, float]) -> list[Block]:
    return [Block(bid, shed_order, i, power) for i, (bid, shed_order, power) in enumerate(items)]


def test_L3_T5_last_in_shed_order_is_kept_first() -> None:
    loads = blocks(("water", 1, 2000), ("floor", 2, 1500), ("living", 3, 1000))
    _amps, kept = share([], loads, 2600, {})
    assert kept == {"living", "floor"}


def test_L3_once_one_does_not_fit_every_earlier_one_is_shed() -> None:
    # The 3 kW floor heating does not fit; the small water heater before it goes too.
    loads = blocks(("water", 1, 500), ("floor", 2, 3000), ("living", 3, 1000))
    _amps, kept = share([], loads, 2000, {})
    assert kept == {"living"}


def test_control_order_charger_minimum_is_kept_before_loads() -> None:
    amps, kept = share([claim("a")], blocks(("water", 1, 2000)), 8 * W3, {})
    assert amps == {"a": 8}
    assert kept == set()


def test_control_order_loads_are_kept_before_extra_current() -> None:
    amps, kept = share([claim("a")], blocks(("water", 1, 2000)), 8 * W3 + 2000, {})
    assert amps == {"a": 8}
    assert kept == {"water"}


def test_control_order_at_risk_extras_are_kept_before_loads() -> None:
    at_risk = Claim("a", (AT_RISK_GROUP, 1), 0, W3, 6, 16)
    amps, kept = share([at_risk], blocks(("water", 1, 2000)), 12 * W3, {})
    assert amps == {"a": 12}
    assert kept == set()


def test_K9_loads_are_kept_before_any_charger_minimum() -> None:
    amps, kept = share(
        [claim("a")], blocks(("water", 1, 2000)), 2000 + 5 * W3, {}, blocks_first=True
    )
    assert amps == {"a": 0}
    assert kept == {"water"}


def test_C22_a_full_circuit_goes_to_the_charger_that_makes_the_most_power() -> None:
    """The real home, 2026-12-15: a 1 phase and a 3 phase car on a 20 A circuit with plenty of
    headroom got 14 A and 6 A (7.3 kW). The 3 phase one first gives about 11 kW."""
    claims = [
        claim("hoyre", circuit_id="c", w_per_a=W1, max_a=20),
        claim("venstre", order=1, circuit_id="c", max_a=20),
    ]
    assert allocate(claims, 40_000, {"c": 20.0}) == {"hoyre": 6, "venstre": 14}


def test_C22_when_the_power_runs_out_first_the_split_stays_even() -> None:
    claims = [
        claim("hoyre", circuit_id="c", w_per_a=W1, max_a=20),
        claim("venstre", order=1, circuit_id="c", max_a=20),
    ]
    shares = allocate(claims, 5000, {"c": 20.0})
    assert abs(shares["hoyre"] * W1 - shares["venstre"] * W3) <= W3


def test_C22_alike_chargers_on_a_full_circuit_still_split_evenly() -> None:
    claims = [claim("a", circuit_id="c", max_a=20), claim("b", order=1, circuit_id="c", max_a=20)]
    assert allocate(claims, 40_000, {"c": 20.0}) == {"a": 10, "b": 10}
