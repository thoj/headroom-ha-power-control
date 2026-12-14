"""Share the available power between chargers (C13 to C15, and the circuit rating).

Chargers are ranked by what they keep longest when power runs short. Every charger first
gets its minimum, in rank order, so the lowest-ranked one is the first to pause. What is
left goes to the best rank first, up to each maximum; chargers of equal rank split it so
their power stays as even as whole amperes allow. No circuit gets more than its rating.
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


def allocate(
    claims: Iterable[Claim], available_w: float, circuit_ratings: Mapping[str, float]
) -> dict[str, int]:
    """Return whole amperes per charger. Zero means the minimum does not fit (pause)."""
    keep = sorted(claims, key=lambda c: (c.rank, c.order))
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

    for claim in keep:  # C12, C14: minimums first, so the lowest rank pauses first.
        if claim.max_a >= claim.min_a and fits(claim, claim.min_a):
            give(claim, claim.min_a)

    for _rank, tier in groupby(keep, key=lambda c: c.rank):  # C13: best rank first.
        members = [c for c in tier if amps[c.id] > 0]
        while True:
            open_ = [c for c in members if amps[c.id] < c.max_a and fits(c, 1)]
            if not open_:
                break
            # C15: the member with the least power gets the next ampere.
            give(min(open_, key=lambda c: (amps[c.id] * c.w_per_a, c.order)), 1)
    return amps
