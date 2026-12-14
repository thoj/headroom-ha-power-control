"""House load from recorded history (Simulation.md, Replay).

Reads the CSV that Home Assistant's history page downloads: one row per state change, with
the columns entity_id, state and last_changed. Each entity holds its value until its next
row. Values that are not numbers, such as unavailable, keep the last good value.
"""

from __future__ import annotations

import bisect
import csv
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from .scenario import ReplaySpec


@dataclass
class Series:
    """One entity's values over time, each held until the next."""

    times: list[datetime] = field(default_factory=list)
    values: list[float] = field(default_factory=list)

    def at(self, now: datetime) -> float:
        index = bisect.bisect_right(self.times, now) - 1
        return self.values[index] if index >= 0 else 0.0


def read_history(path: Path) -> dict[str, Series]:
    """Every entity in the file, with its numeric values in time order."""
    rows: dict[str, list[tuple[datetime, float]]] = {}
    with path.open(encoding="utf-8", newline="") as handle:
        for row in csv.DictReader(handle):
            try:
                value = float(row["state"])
            except ValueError:
                continue  # unavailable, unknown: the last good value holds.
            at = datetime.fromisoformat(row["last_changed"].replace("Z", "+00:00"))
            rows.setdefault(row["entity_id"], []).append((at, value))
    history = {}
    for entity, points in rows.items():
        points.sort()
        history[entity] = Series([t for t, _ in points], [v for _, v in points])
    return history


@dataclass
class ReplayHouse:
    """The recorded import power, less the power of the entities that are simulated."""

    imported: Series
    subtracted: list[Series]
    scale: float = 1.0  # 1000 when the file is in kW.

    @classmethod
    def from_spec(cls, spec: ReplaySpec) -> ReplayHouse:
        history = read_history(spec.file)
        missing = [e for e in (spec.import_entity, *spec.subtract) if e not in history]
        if missing:
            raise ValueError(f"{spec.file}: no values for {', '.join(missing)}")
        return cls(
            history[spec.import_entity],
            [history[e] for e in spec.subtract],
            1000.0 if spec.unit == "kW" else 1.0,
        )

    @property
    def span(self) -> tuple[datetime, datetime]:
        return self.imported.times[0], self.imported.times[-1]

    def power_w(self, now: datetime) -> float:
        load = self.imported.at(now) - sum(s.at(now) for s in self.subtracted)
        return max(load * self.scale, 0.0)
