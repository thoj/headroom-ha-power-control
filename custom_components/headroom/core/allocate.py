"""Share the available power between chargers, loads and thermostats.

The control order (requirements, "Control behaviour") read from the bottom up is the order
in which things are kept when power runs short:

1. every running charger's minimum, best rank first, so the lowest rank pauses first;
2. extra current for chargers whose cars are at risk;
3. sheddable loads and thermostats, the last in shed order first (L3, T5);
4. extra current for the other chargers, best rank first (C13).

With K9 the loads and thermostats come before step 1 instead. Chargers of equal rank split
their extra current so their power stays as even as whole amperes allow (C15), and no
circuit gets more than its rating (C21). Loads and thermostats are all or nothing, and are
kept strictly in order: once one does not fit, every one shed before it goes too.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from itertools import groupby

_EPS = 1e-9


@dataclass(frozen=True)
class Claim:
    """One charger asking for current.

    ``rank`` sorts best first: (deadline group, priority). ``order`` is the order added,
    which breaks ties.
    """

    id: str
    rank: tuple[int, int]
    order: int
    w_per_a: float
    min_a: int
    max_a: int
    circuit_id: str | None = None


@dataclass(frozen=True)
class Block:
    """One load or thermostat: kept whole or shed. ``shed_order`` 1 is shed first."""

    id: str
    shed_order: int
    order: int
    power_w: float


# Chargers in this deadline group or better keep their extra current before the blocks.
AT_RISK_GROUP = 0


def allocate(
    claims: Iterable[Claim], available_w: float, circuit_ratings: Mapping[str, float]
) -> dict[str, int]:
    """Return whole amperes per charger. Zero means the minimum does not fit (pause)."""
    return share(claims, (), available_w, circuit_ratings)[0]


def share(
    claims: Iterable[Claim],
    blocks: Iterable[Block],
    available_w: float,
    circuit_ratings: Mapping[str, float],
    *,
    blocks_first: bool = False,
) -> tuple[dict[str, int], set[str]]:
    """Return whole amperes per charger and the ids of the blocks that are kept."""
    keep = sorted(claims, key=lambda c: (c.rank, c.order))
    kept_blocks: set[str] = set()
    amps = {c.id: 0 for c in keep}
    used_on: dict[str, float] = {}
    spare = available_w

    def fits(claim: Claim, add_a: int) -> bool:
        if add_a * claim.w_per_a > spare + _EPS:
            return False
        if claim.circuit_id is None:
            return True
        rating = circuit_ratings[claim.circuit_id]
        return used_on.get(claim.circuit_id, 0.0) + add_a <= rating + _EPS

    def give(claim: Claim, add_a: int) -> None:
        nonlocal spare
        amps[claim.id] += add_a
        spare -= add_a * claim.w_per_a
        if claim.circuit_id is not None:
            used_on[claim.circuit_id] = used_on.get(claim.circuit_id, 0.0) + add_a

    def keep_blocks() -> None:
        nonlocal spare
        for block in sorted(blocks, key=lambda b: (-b.shed_order, -b.order)):
            if block.power_w > spare + _EPS:
                return  # L3: everything shed before this one goes too.
            kept_blocks.add(block.id)
            spare -= block.power_w

    def extras(tiers: list[list[Claim]]) -> None:
        for tier in tiers:  # C13: best rank first.
            members = [c for c in tier if amps[c.id] > 0]
            while True:
                open_ = [c for c in members if amps[c.id] < c.max_a and fits(c, 1)]
                if not open_:
                    break
                # C15: the member with the least power gets the next ampere.
                give(min(open_, key=lambda c: (amps[c.id] * c.w_per_a, c.order)), 1)

    if blocks_first:  # K9: loads and thermostats are kept before any charger.
        keep_blocks()
    for claim in keep:  # C12, C14: minimums first, so the lowest rank pauses first.
        if claim.max_a >= claim.min_a and fits(claim, claim.min_a):
            give(claim, claim.min_a)
    tiers = [list(t) for _rank, t in groupby(keep, key=lambda c: c.rank)]
    extras([t for t in tiers if t[0].rank[0] <= AT_RISK_GROUP])
    if not blocks_first:
        keep_blocks()
    extras([t for t in tiers if t[0].rank[0] > AT_RISK_GROUP])
    return amps, kept_blocks
