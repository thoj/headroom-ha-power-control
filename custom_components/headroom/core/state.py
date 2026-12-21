"""The one state object the controller keeps between steps (R5, N3).

``ControlState`` is copied, never shared, between steps: ``step`` takes one and returns a
new one. ``to_dict`` and ``from_dict`` give a JSON-safe form for storage.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, NamedTuple

from .model import MeterReading


def _dt(value: str | None) -> datetime | None:
    return datetime.fromisoformat(value) if value is not None else None


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


def _shallow[T](obj: T) -> T:
    """A shallow copy, as copy.copy makes, at a fraction of its cost (it runs every step)."""
    clone = object.__new__(type(obj))
    clone.__dict__.update(obj.__dict__)
    return clone


@dataclass(frozen=True)
class LimitChange:
    """O12: a change of a charger's reported dynamic limit that the addon did not make."""

    at: datetime
    from_a: int
    to_a: int
    sent_a: int | None  # The limit the addon had sent, if any.
    status: str
    since_command_s: float | None  # Since the addon's last command to the charger.
    last_command: str | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "at": self.at.isoformat(),
            "from_a": self.from_a,
            "to_a": self.to_a,
            "sent_a": self.sent_a,
            "status": self.status,
            "since_command_s": self.since_command_s,
            "last_command": self.last_command,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> LimitChange:
        since = data.get("since_command_s")
        return cls(
            at=datetime.fromisoformat(data["at"]),
            from_a=int(data["from_a"]),
            to_a=int(data["to_a"]),
            sent_a=data.get("sent_a"),
            status=str(data.get("status", "")),
            since_command_s=None if since is None else float(since),
            last_command=data.get("last_command"),
        )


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
    under_draw_since: datetime | None = None
    not_drawing_since: datetime | None = None
    phases_seen: int | None = None  # From power against current; 1 for a 1 phase car (C11).
    last_status: str | None = None  # U9: to see a cable plugged in.
    last_online: bool | None = None  # U9: to see a charger come back after a restart.
    charge_now: bool = False  # C18: skips the not-before time and goes first; off at unplug.
    excluded: bool = False  # C18: left alone, its draw counted as house load.
    released: bool = False  # Its limit was set to its maximum on exclusion or master off.
    other_service_noticed: bool = False  # O11: the user was told once.
    held_back_since: datetime | None = None  # S13: connected, needing energy, drawing nothing.
    held_back_noticed: bool = False
    smart_charging_noticed: bool = False  # C19: told once while it is on.
    limit_follows: bool = False  # C5: resumed at Easee's 32 A; the addon's limit is due.
    seen_matching_a: int | None = None  # O11: the sent limit, once the charger reported it.
    foreign_changes: int = 0  # O11: changes away from it that the addon did not make.
    foreign_since: datetime | None = None
    # O12: the reported limit at the last step, the addon's last command and the values it can
    # explain, and the log. A tuple, so a copied state never shares a list it changes.
    last_reported_a: int | None = None
    last_command: str | None = None
    last_command_at: datetime | None = None
    expected_a: tuple[int, ...] = ()
    limit_changes: tuple[LimitChange, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "last_reported_a": self.last_reported_a,
            "last_command": self.last_command,
            "last_command_at": _iso(self.last_command_at),
            "expected_a": list(self.expected_a),
            "limit_changes": [c.to_dict() for c in self.limit_changes],
            "charge_now": self.charge_now,
            "excluded": self.excluded,
            "released": self.released,
            "other_service_noticed": self.other_service_noticed,
            "held_back_since": _iso(self.held_back_since),
            "held_back_noticed": self.held_back_noticed,
            "smart_charging_noticed": self.smart_charging_noticed,
            "limit_follows": self.limit_follows,
            "seen_matching_a": self.seen_matching_a,
            "foreign_changes": self.foreign_changes,
            "foreign_since": _iso(self.foreign_since),
            "phases_seen": self.phases_seen,
            "last_status": self.last_status,
            "last_online": self.last_online,
            "under_draw_since": _iso(self.under_draw_since),
            "not_drawing_since": _iso(self.not_drawing_since),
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
            under_draw_since=_dt(data.get("under_draw_since")),
            not_drawing_since=_dt(data.get("not_drawing_since")),
            phases_seen=data.get("phases_seen"),
            last_status=data.get("last_status"),
            last_online=data.get("last_online"),
            charge_now=bool(data.get("charge_now", False)),
            excluded=bool(data.get("excluded", False)),
            released=bool(data.get("released", False)),
            other_service_noticed=bool(data.get("other_service_noticed", False)),
            held_back_since=_dt(data.get("held_back_since")),
            held_back_noticed=bool(data.get("held_back_noticed", False)),
            smart_charging_noticed=bool(data.get("smart_charging_noticed", False)),
            limit_follows=bool(data.get("limit_follows", False)),
            seen_matching_a=data.get("seen_matching_a"),
            foreign_changes=int(data.get("foreign_changes", 0)),
            foreign_since=_dt(data.get("foreign_since")),
            last_reported_a=data.get("last_reported_a"),
            last_command=data.get("last_command"),
            last_command_at=_dt(data.get("last_command_at")),
            expected_a=tuple(int(a) for a in data.get("expected_a", ())),
            limit_changes=tuple(LimitChange.from_dict(c) for c in data.get("limit_changes", ())),
        )


@dataclass
class CircuitState:
    """One Easee circuit: the phases it is on and the circuit limit last sent (C8, U6)."""

    phases: int = 3
    phase_changed_at: datetime | None = None
    three_fits_since: datetime | None = None  # C9
    sent_a: tuple[int, int, int] | None = None
    sent_at: datetime | None = None
    resend_reason: str | None = None  # U9: send again at once, and why.
    released: bool = False  # Set to its rating with no time to live; no safety net now.

    def to_dict(self) -> dict[str, Any]:
        return {
            "released": self.released,
            "phases": self.phases,
            "phase_changed_at": _iso(self.phase_changed_at),
            "three_fits_since": _iso(self.three_fits_since),
            "sent_a": None if self.sent_a is None else list(self.sent_a),
            "sent_at": _iso(self.sent_at),
            "resend_reason": self.resend_reason,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> CircuitState:
        sent = data.get("sent_a")
        return cls(
            phases=int(data.get("phases", 3)),
            phase_changed_at=_dt(data.get("phase_changed_at")),
            three_fits_since=_dt(data.get("three_fits_since")),
            sent_a=None if sent is None else (int(sent[0]), int(sent[1]), int(sent[2])),
            sent_at=_dt(data.get("sent_at")),
            resend_reason=data.get("resend_reason"),
            released=bool(data.get("released", False)),
        )


@dataclass
class CarState:
    """What the controller remembers about one car, for one charging session.

    ``assumed_base_pct`` is the assumed charge when it was last set (plug-in, the user, or
    a fresh real value), and ``delivered_kwh`` the grid energy delivered since (S5): the
    charger's power added up over time (``powered_kwh``), or its session energy reading
    when that is higher.
    """

    connected: bool = False
    assumed_base_pct: float | None = None
    delivered_kwh: float = 0.0
    powered_kwh: float = 0.0
    session_base_kwh: float | None = None
    assumed_set_at: datetime | None = None
    deadline: str = "no plan"
    deadline_checked_at: datetime | None = None
    miss_notified: bool = False
    target_reached_pct: float | None = None  # S9: the target a real charge reached.
    finished: bool = False  # S7: the charger reported the car done this session.

    def to_dict(self) -> dict[str, Any]:
        return {
            "connected": self.connected,
            "assumed_base_pct": self.assumed_base_pct,
            "delivered_kwh": self.delivered_kwh,
            "powered_kwh": self.powered_kwh,
            "session_base_kwh": self.session_base_kwh,
            "assumed_set_at": _iso(self.assumed_set_at),
            "deadline": self.deadline,
            "deadline_checked_at": _iso(self.deadline_checked_at),
            "miss_notified": self.miss_notified,
            "target_reached_pct": self.target_reached_pct,
            "finished": self.finished,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> CarState:
        return cls(
            connected=bool(data.get("connected", False)),
            assumed_base_pct=data.get("assumed_base_pct"),
            delivered_kwh=float(data.get("delivered_kwh", 0.0)),
            powered_kwh=float(data.get("powered_kwh", 0.0)),
            session_base_kwh=data.get("session_base_kwh"),
            assumed_set_at=_dt(data.get("assumed_set_at")),
            deadline=str(data.get("deadline", "no plan")),
            deadline_checked_at=_dt(data.get("deadline_checked_at")),
            miss_notified=bool(data.get("miss_notified", False)),
            target_reached_pct=data.get("target_reached_pct"),
            finished=bool(data.get("finished", False)),
        )


@dataclass
class ShedState:
    """What the controller remembers about one load or thermostat (L8, T10).

    ``shed`` is set while the addon has the load turned off or the thermostat turned down.
    ``stored_target_c`` is the target the thermostat had, and gets back exactly (T3);
    ``set_target_c`` the one the addon set, so a change by a person shows (T9).
    """

    shed: bool = False
    shed_at: datetime | None = None
    stored_target_c: float | None = None
    set_target_c: float | None = None
    protected_until: datetime | None = None
    hands_off_until: datetime | None = None
    restore_since: datetime | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "shed": self.shed,
            "shed_at": _iso(self.shed_at),
            "stored_target_c": self.stored_target_c,
            "set_target_c": self.set_target_c,
            "protected_until": _iso(self.protected_until),
            "hands_off_until": _iso(self.hands_off_until),
            "restore_since": _iso(self.restore_since),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ShedState:
        return cls(
            shed=bool(data.get("shed", False)),
            shed_at=_dt(data.get("shed_at")),
            stored_target_c=data.get("stored_target_c"),
            set_target_c=data.get("set_target_c"),
            protected_until=_dt(data.get("protected_until")),
            hands_off_until=_dt(data.get("hands_off_until")),
            restore_since=_dt(data.get("restore_since")),
        )


class Draw(NamedTuple):
    """K2: one charger's, load's or thermostat's draw, and its last change."""

    power_w: float
    counted: bool  # Counted out of the house load now: the addon controls it.
    before_w: float  # The draw before the last change,
    before_counted: bool  # and whether it was counted out then.
    changed_at: datetime | None = None  # The entity's time for the change, if it gives one.
    seen_at: datetime | None = None  # The step that first saw it; None: no change yet.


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
    cars: dict[str, CarState] = field(default_factory=dict)
    shed: dict[str, ShedState] = field(default_factory=dict)
    circuits: dict[str, CircuitState] = field(default_factory=dict)
    nothing_left_window: datetime | None = None
    # B7: this month's day peaks by local ISO date, and the clock hour being added up.
    day_peaks: tuple[tuple[str, float], ...] = ()
    peak_hour_start: str | None = None
    peak_hour_kwh: float = 0.0
    month_key: str | None = None
    month_complete: bool = False  # The controller has seen every hour of this month.
    enabled: bool = True  # K8: the master switch.
    # K6: the last usable meter reading, held through a short dropout. Not stored: after a
    # restart there is nothing to hold.
    last_meter: MeterReading | None = field(default=None, compare=False)
    # K2: the meter sample in use and the step that first saw it; and for each charger, load
    # and thermostat its draw, its draw before its last change, when that change happened
    # (the entity's own time, if it gives one) and the step that first saw it. Not stored,
    # like the reading. Replaced each step, never changed in place.
    meter_seen: tuple[datetime, datetime] | None = field(default=None, compare=False)
    draws: dict[str, Draw] = field(default_factory=dict, compare=False)

    def copy(self) -> ControlState:
        """A copy safe to change without touching this one. Cheap: tuples are shared."""
        clone = _shallow(self)
        clone.chargers = {k: _shallow(v) for k, v in self.chargers.items()}
        clone.cars = {k: _shallow(v) for k, v in self.cars.items()}
        clone.shed = {k: _shallow(v) for k, v in self.shed.items()}
        clone.circuits = {k: _shallow(v) for k, v in self.circuits.items()}
        return clone

    def circuit(self, circuit_id: str) -> CircuitState:
        """The state for one circuit, created on first use."""
        found = self.circuits.get(circuit_id)
        if found is None:  # Not setdefault: that builds a new state on every call.
            found = self.circuits[circuit_id] = CircuitState()
        return found

    def item(self, item_id: str) -> ShedState:
        """The state for one load or thermostat, created on first use."""
        found = self.shed.get(item_id)
        if found is None:  # Not setdefault: that builds a new state on every call.
            found = self.shed[item_id] = ShedState()
        return found

    def car(self, car_id: str) -> CarState:
        """The state for one car, created on first use."""
        found = self.cars.get(car_id)
        if found is None:  # Not setdefault: that builds a new state on every call.
            found = self.cars[car_id] = CarState()
        return found

    def charger(self, charger_id: str) -> ChargerState:
        """The state for one charger, created on first use."""
        found = self.chargers.get(charger_id)
        if found is None:  # Not setdefault: that builds a new state on every call.
            found = self.chargers[charger_id] = ChargerState()
        return found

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
            "cars": {k: v.to_dict() for k, v in self.cars.items()},
            "shed": {k: v.to_dict() for k, v in self.shed.items()},
            "circuits": {k: v.to_dict() for k, v in self.circuits.items()},
            "nothing_left_window": _iso(self.nothing_left_window),
            "day_peaks": [[day, kwh] for day, kwh in self.day_peaks],
            "peak_hour_start": self.peak_hour_start,
            "peak_hour_kwh": self.peak_hour_kwh,
            "month_key": self.month_key,
            "month_complete": self.month_complete,
            "enabled": self.enabled,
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
            cars={k: CarState.from_dict(v) for k, v in data.get("cars", {}).items()},
            shed={k: ShedState.from_dict(v) for k, v in data.get("shed", {}).items()},
            circuits={k: CircuitState.from_dict(v) for k, v in data.get("circuits", {}).items()},
            nothing_left_window=_dt(data.get("nothing_left_window")),
            day_peaks=tuple((str(day), float(kwh)) for day, kwh in data.get("day_peaks", [])),
            peak_hour_start=data.get("peak_hour_start"),
            peak_hour_kwh=float(data.get("peak_hour_kwh", 0.0)),
            month_key=data.get("month_key"),
            month_complete=bool(data.get("month_complete", False)),
            enabled=bool(data.get("enabled", True)),
        )
