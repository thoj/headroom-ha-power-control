"""Records every tick of a run and sums it up as figures (docs/Simulation.md, "Results")."""

from __future__ import annotations

import csv
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from custom_components.headroom.core.model import ChargerCommand, SetCircuitLimit, SheddingCommand


@dataclass(frozen=True)
class ChargerRow:
    status: str
    limit_a: int | None
    current_a: int
    power_w: float
    soc_pct: float | None
    deadline: str | None = None
    phases: int = 3


@dataclass(frozen=True)
class TickRow:
    time: datetime
    house_w: float
    import_w: float
    window_kwh: float
    projected_kwh: float
    headroom_kwh: float
    safe_mode: bool
    chargers: dict[str, ChargerRow]
    commands: tuple[str, ...]
    items: dict[str, str] = field(default_factory=dict)
    views: dict[str, str] = field(default_factory=dict)
    budget_kwh: float = 0.0


@dataclass(frozen=True)
class SentCommand:
    """A command and whether it lowered or raised what the charger had."""

    time: datetime
    command: ChargerCommand
    reduction: bool
    increase: bool


@dataclass
class Figures:
    """The short set of figures every run ends with, so two versions can be compared."""

    highest_hour_kwh: float = 0.0
    hours_over_budget: int = 0
    energy_to_car_kwh: dict[str, float] = field(default_factory=dict)
    deadlines_met: dict[str, bool] = field(default_factory=dict)
    updates_per_charger: dict[str, int] = field(default_factory=dict)


@dataclass
class Recorder:
    rows: list[TickRow] = field(default_factory=list)
    window_totals: dict[datetime, float] = field(default_factory=dict)
    window_budgets: dict[datetime, float] = field(default_factory=dict)
    month_averages: dict[str, float] = field(default_factory=dict)
    sent: list[SentCommand] = field(default_factory=list)
    energy_to_car_kwh: dict[str, float] = field(default_factory=dict)
    updates_per_charger: dict[str, int] = field(default_factory=dict)
    notifications: list[tuple[datetime, str]] = field(default_factory=list)
    shed_sent: list[tuple[datetime, SheddingCommand]] = field(default_factory=list)
    minutes_off: dict[str, float] = field(default_factory=dict)
    circuit_sent: list[tuple[datetime, SetCircuitLimit]] = field(default_factory=list)

    def figures(self, budget_kwh: float, deadlines_met: dict[str, bool]) -> Figures:
        totals = list(self.window_totals.values())
        return Figures(
            highest_hour_kwh=max(totals, default=0.0),
            hours_over_budget=sum(
                1
                for w, t in self.window_totals.items()
                if t > self.window_budgets.get(w, budget_kwh) + 1e-6
            ),
            energy_to_car_kwh=dict(self.energy_to_car_kwh),
            deadlines_met=dict(deadlines_met),
            updates_per_charger=dict(self.updates_per_charger),
        )

    def write_csv(self, path: Path) -> None:
        """Write the timeline of a run, one row per tick."""
        path.parent.mkdir(parents=True, exist_ok=True)
        charger_ids = sorted({cid for row in self.rows for cid in row.chargers})
        item_ids = sorted({iid for row in self.rows for iid in row.items})
        with path.open("w", newline="", encoding="utf-8") as handle:
            writer = csv.writer(handle)
            header = [
                "time",
                "house_w",
                "import_w",
                "window_kwh",
                "projected_kwh",
                "headroom_kwh",
                "safe_mode",
                "budget_kwh",
            ]
            for cid in charger_ids:
                header += [
                    f"{cid}_status",
                    f"{cid}_limit_a",
                    f"{cid}_current_a",
                    f"{cid}_power_w",
                    f"{cid}_soc_pct",
                    f"{cid}_deadline",
                    f"{cid}_phases",
                ]
            writer.writerow([*header, *item_ids, "commands"])
            for row in self.rows:
                values: list[object] = [
                    row.time.isoformat(),
                    round(row.house_w),
                    round(row.import_w),
                    round(row.window_kwh, 4),
                    round(row.projected_kwh, 4),
                    round(row.headroom_kwh, 4),
                    row.safe_mode,
                    round(row.budget_kwh, 3),
                ]
                for cid in charger_ids:
                    c = row.chargers.get(cid)
                    values += (
                        [
                            c.status,
                            c.limit_a,
                            c.current_a,
                            round(c.power_w),
                            None if c.soc_pct is None else round(c.soc_pct, 2),
                            c.deadline,
                            c.phases,
                        ]
                        if c
                        else [None] * 7
                    )
                values += [row.items.get(iid) for iid in item_ids]
                writer.writerow([*values, " | ".join(row.commands)])
