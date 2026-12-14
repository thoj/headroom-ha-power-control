"""The one state object the controller keeps between steps (R5, N3).

``ControlState`` is copied, never shared, between steps: ``step`` takes one and returns a
new one. ``to_dict`` and ``from_dict`` give a JSON-safe form for storage.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import datetime
from typing import Any


def _dt(value: str | None) -> datetime | None:
    return datetime.fromisoformat(value) if value is not None else None


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


@dataclass
class ChargerState:
    """What the controller remembers about one charger."""

    last_sent_a: int | None = None
    last_sent_at: datetime | None = None
    resends: int = 0
    paused_by_us: bool = False
    paused_at: datetime | None = None
    raise_since: datetime | None = None
    raise_floor_a: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "last_sent_a": self.last_sent_a,
            "last_sent_at": _iso(self.last_sent_at),
            "resends": self.resends,
            "paused_by_us": self.paused_by_us,
            "paused_at": _iso(self.paused_at),
            "raise_since": _iso(self.raise_since),
            "raise_floor_a": self.raise_floor_a,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ChargerState:
        return cls(
            last_sent_a=data.get("last_sent_a"),
            last_sent_at=_dt(data.get("last_sent_at")),
            resends=int(data.get("resends", 0)),
            paused_by_us=bool(data.get("paused_by_us", False)),
            paused_at=_dt(data.get("paused_at")),
            raise_since=_dt(data.get("raise_since")),
            raise_floor_a=data.get("raise_floor_a"),
        )


@dataclass
class ControlState:
    """Everything the controller remembers between steps.

    ``integrated_kwh`` is this window's import built from power over time (M3).
    ``meter_hour_trusted`` turns on once the meter's own hour counter has reset into this
    window, so a counter that resets late cannot carry the last hour's total into the new
    one (M6). ``meter_hour_offset_kwh`` is this window's energy from before that reset, which
    the counter booked to the previous hour. ``meter_hour_max_kwh`` is the highest corrected
    hour import seen in this window. ``window_from_rollover`` is set when the controller ran
    through the boundary into this window, so a stale counter value is possible.
    """

    window_start: datetime | None = None
    window_from_rollover: bool = False
    integrated_kwh: float = 0.0
    last_step_at: datetime | None = None
    last_power_w: float | None = None
    meter_hour_max_kwh: float | None = None
    last_meter_hour_kwh: float | None = None
    meter_hour_trusted: bool = False
    meter_hour_offset_kwh: float = 0.0
    hourly_totals: tuple[tuple[datetime, float], ...] = ()
    safe_mode: bool = False
    headroom_positive_since: datetime | None = None
    last_reason: str | None = None
    chargers: dict[str, ChargerState] = field(default_factory=dict)

    def copy(self) -> ControlState:
        """A copy safe to change without touching this one. Cheap: tuples are shared."""
        return replace(self, chargers={k: replace(v) for k, v in self.chargers.items()})

    def charger(self, charger_id: str) -> ChargerState:
        """The state for one charger, created on first use."""
        return self.chargers.setdefault(charger_id, ChargerState())

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": 1,
            "window_start": _iso(self.window_start),
            "window_from_rollover": self.window_from_rollover,
            "integrated_kwh": self.integrated_kwh,
            "last_step_at": _iso(self.last_step_at),
            "last_power_w": self.last_power_w,
            "meter_hour_max_kwh": self.meter_hour_max_kwh,
            "last_meter_hour_kwh": self.last_meter_hour_kwh,
            "meter_hour_trusted": self.meter_hour_trusted,
            "meter_hour_offset_kwh": self.meter_hour_offset_kwh,
            "hourly_totals": [[start.isoformat(), kwh] for start, kwh in self.hourly_totals],
            "safe_mode": self.safe_mode,
            "headroom_positive_since": _iso(self.headroom_positive_since),
            "last_reason": self.last_reason,
            "chargers": {k: v.to_dict() for k, v in self.chargers.items()},
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ControlState:
        return cls(
            window_start=_dt(data.get("window_start")),
            window_from_rollover=bool(data.get("window_from_rollover", False)),
            integrated_kwh=float(data.get("integrated_kwh", 0.0)),
            last_step_at=_dt(data.get("last_step_at")),
            last_power_w=data.get("last_power_w"),
            meter_hour_max_kwh=data.get("meter_hour_max_kwh"),
            last_meter_hour_kwh=data.get("last_meter_hour_kwh"),
            meter_hour_trusted=bool(data.get("meter_hour_trusted", False)),
            meter_hour_offset_kwh=float(data.get("meter_hour_offset_kwh", 0.0)),
            hourly_totals=tuple(
                (datetime.fromisoformat(start), float(kwh))
                for start, kwh in data.get("hourly_totals", [])
            ),
            safe_mode=bool(data.get("safe_mode", False)),
            headroom_positive_since=_dt(data.get("headroom_positive_since")),
            last_reason=data.get("last_reason"),
            chargers={k: ChargerState.from_dict(v) for k, v in data.get("chargers", {}).items()},
        )
