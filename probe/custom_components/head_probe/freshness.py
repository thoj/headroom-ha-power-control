"""How fresh an entity's value is: changes and same-value writes, timed apart.

Home Assistant fires state_changed when the state or an attribute changes, and
state_reported (State.last_reported) when the same value is written again. Both count as
updates here, so an entity that keeps writing an unchanged value still counts as fresh.
Intervals are split by whether the charger was charging at the time. Counts and interval
stats are kept in the timeline's store; the timeline itself only holds changes.
"""

from __future__ import annotations

import math
from collections import Counter, deque
from typing import Any

from homeassistant.util import dt as dt_util

from .const import GAPS_KEPT

BUCKETS = ("charging", "other")


class Gaps:
    """Intervals in seconds: count, min, avg, max, and the 90th percentile of recent ones."""

    def __init__(self) -> None:
        """Start empty."""
        self.count = 0
        self.total = 0.0
        self.min = math.inf
        self.max = 0.0
        self.recent: deque[float] = deque(maxlen=GAPS_KEPT)

    def add(self, value: float) -> None:
        """Add one interval."""
        self.count += 1
        self.total += value
        self.min = min(self.min, value)
        self.max = max(self.max, value)
        self.recent.append(round(value, 1))

    def p90(self) -> float | None:
        """90th percentile of the recent intervals."""
        if not self.recent:
            return None
        ordered = sorted(self.recent)
        return ordered[min(len(ordered) - 1, math.ceil(0.9 * len(ordered)) - 1)]

    def as_dict(self) -> dict[str, Any]:
        """Summary in seconds."""
        if not self.count:
            return {"count": 0}
        return {
            "count": self.count,
            "min": round(self.min, 1),
            "avg": round(self.total / self.count, 1),
            "p90": self.p90(),
            "max": round(self.max, 1),
        }

    def short(self) -> str:
        """Return 'min/avg/p90/max s (n)'."""
        if not self.count:
            return "no data"
        return (
            f"{self.min:.0f}/{self.total / self.count:.0f}/{self.p90():.0f}/{self.max:.0f} s "
            f"(n={self.count})"
        )

    def to_store(self) -> dict[str, Any]:
        """Data for the store."""
        return {
            "count": self.count,
            "total": round(self.total, 1),
            "min": None if self.min == math.inf else self.min,
            "max": self.max,
            "recent": list(self.recent),
        }

    @classmethod
    def from_store(cls, data: dict[str, Any] | None) -> Gaps:
        """Rebuild from the store."""
        gaps = cls()
        if data:
            gaps.count = int(data.get("count", 0))
            gaps.total = float(data.get("total", 0.0))
            gaps.min = math.inf if data.get("min") is None else float(data["min"])
            gaps.max = float(data.get("max", 0.0))
            gaps.recent.extend(float(v) for v in data.get("recent", []))
        return gaps


class Freshness:
    """Updates of one entity, split into while charging and otherwise.

    Unavailable and unknown are not updates; the gap runs on until a usable value comes.
    The first update after a start opens new gaps, so restarts are not counted as gaps.
    """

    def __init__(self, entity_id: str, charger: str | None, role: str) -> None:
        """Start empty."""
        self.entity_id = entity_id
        self.charger = charger
        self.role = role
        self.changes: Counter[str] = Counter()
        self.reports: Counter[str] = Counter()
        self.gaps = {b: Gaps() for b in BUCKETS}  # between any updates (last_reported)
        self.change_gaps = {b: Gaps() for b in BUCKETS}  # between changes (last_changed)
        self.last_update: float | None = None
        self.last_change: float | None = None
        self.longest_reports_only_s = 0.0
        self.longest_reports_only_at: str | None = None

    def update(self, t: float, *, changed: bool, usable: bool, charging: bool) -> None:
        """Record one state_changed (changed=True) or state_reported (changed=False)."""
        if not usable:
            return
        bucket = BUCKETS[0] if charging else BUCKETS[1]
        (self.changes if changed else self.reports)[bucket] += 1
        if self.last_update is not None:
            self.gaps[bucket].add(t - self.last_update)
        self.last_update = t
        if changed:
            if self.last_change is not None:
                self.change_gaps[bucket].add(t - self.last_change)
            self.last_change = t
        elif self.last_change is not None and t - self.last_change > self.longest_reports_only_s:
            # The value has not changed since last_change, yet it is still being written.
            self.longest_reports_only_s = round(t - self.last_change, 1)
            self.longest_reports_only_at = dt_util.utc_from_timestamp(t).isoformat(
                timespec="seconds"
            )

    def open_gap(self, now: float) -> float | None:
        """Seconds since the last usable update, or None if none this run."""
        return round(now - self.last_update, 1) if self.last_update is not None else None

    def as_dict(self, now: float | None = None) -> dict[str, Any]:
        """Summary for the answer details."""
        return {
            "entity_id": self.entity_id,
            "charger": self.charger,
            "role": self.role,
            "changes": dict(self.changes),
            "same_value_writes": dict(self.reports),
            "update_interval_s": {b: g.as_dict() for b, g in self.gaps.items()},
            "change_interval_s": {b: g.as_dict() for b, g in self.change_gaps.items()},
            "longest_unchanged_while_written_s": self.longest_reports_only_s,
            "longest_unchanged_while_written_at": self.longest_reports_only_at,
            "seconds_since_last_update": self.open_gap(now) if now else None,
        }

    def to_store(self) -> dict[str, Any]:
        """Counts and interval stats for the store (not the last update times)."""
        return {
            "charger": self.charger,
            "role": self.role,
            "changes": dict(self.changes),
            "reports": dict(self.reports),
            "gaps": {b: g.to_store() for b, g in self.gaps.items()},
            "change_gaps": {b: g.to_store() for b, g in self.change_gaps.items()},
            "longest_reports_only_s": self.longest_reports_only_s,
            "longest_reports_only_at": self.longest_reports_only_at,
        }

    def restore(self, data: dict[str, Any] | None) -> None:
        """Take counts and stats from the store."""
        if not data:
            return
        self.changes = Counter(data.get("changes", {}))
        self.reports = Counter(data.get("reports", {}))
        self.gaps = {b: Gaps.from_store(data.get("gaps", {}).get(b)) for b in BUCKETS}
        self.change_gaps = {b: Gaps.from_store(data.get("change_gaps", {}).get(b)) for b in BUCKETS}
        self.longest_reports_only_s = float(data.get("longest_reports_only_s", 0.0))
        self.longest_reports_only_at = data.get("longest_reports_only_at")
