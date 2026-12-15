"""Scenario files: a house, timed events and what must hold at the end (docs/Simulation.md).

Times written as "HH:MM" mean the first such local time at or after the scenario start.
Full ISO times are also accepted.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime, time, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import yaml

from custom_components.headroom.core.model import ControlMode, PhaseMode

DEFAULT_TIMEZONE = "Europe/Oslo"


@dataclass(frozen=True)
class CarSpec:
    capacity_kwh: float
    charge: float
    target: float = 80.0
    ready_by: datetime | None = None
    plug_in: datetime | None = None
    unplug: datetime | None = None  # The cable comes out; no plug-in again.
    max_current_a: int = 32
    phases: int = 3
    efficiency: float = 0.9
    reports_soc: bool = True
    assumed: float = 40.0
    not_before: time | None = None


@dataclass(frozen=True)
class CircuitSpec:
    name: str
    rated_current_a: float


@dataclass(frozen=True)
class ChargerSpec:
    name: str
    phase_mode: PhaseMode = PhaseMode.THREE
    voltage: int = 230
    min_current_a: int = 6
    max_current_a: int = 16
    priority: int = 1
    hardware_max_a: int = 32
    apply_delay_s: float = 3.0
    car: CarSpec | None = None
    circuit: str | None = None
    reports_current: bool = True
    phase_switch_s: float = 30.0
    control_mode: ControlMode = ControlMode.FULL
    # Limits only: when another service, such as Tibber, lets the car charge (O1). None
    # means it always does.
    service_windows: tuple[tuple[datetime, datetime], ...] | None = None
    # G1: "easee", or "generic" for a number entity with an optional charging switch.
    charger_type: str = "easee"
    charge_switch: bool = True  # Generic: a switch pauses it.
    number_min_a: int = 6  # Generic: the number's minimum; 0 lets a 0 A limit stop it.
    reports_status: bool = True  # Generic: a status entity, or only the power drawn.


@dataclass(frozen=True)
class RestartSpec:
    """A charger reboots at ``at`` and is off line for ``down_s`` seconds (U9)."""

    charger: str
    at: datetime
    down_s: float = 60.0


@dataclass(frozen=True)
class OverrideSpec:
    """At ``at`` the user turns charge now, excluded (C18) or the master switch (K8) on or off."""

    at: datetime
    kind: str  # charge_now, excluded or master
    on: bool
    charger: str | None = None


@dataclass(frozen=True)
class ForeignLimitSpec:
    """At ``at`` another service sets the charger dynamic limit (O10, O11)."""

    charger: str
    at: datetime
    limit_a: int


@dataclass(frozen=True)
class ReplaySpec:
    """House load from recorded history, a Home Assistant history CSV (Simulation.md, Replay).

    The house load is the import power minus the power of the listed entities, such as the
    chargers that were charging then, which the simulated chargers stand in for.
    """

    file: Path
    import_entity: str
    subtract: tuple[str, ...] = ()
    unit: str = "W"


@dataclass(frozen=True)
class LoadSpec:
    name: str
    rated_w: float
    shed_order: int = 1
    power_entity: bool = True
    cycle_on_min: float | None = None
    cycle_off_min: float | None = None
    min_off_min: float = 5
    max_off_min: float = 60
    min_on_min: float = 15
    unavailable: tuple[tuple[datetime, datetime], ...] = ()
    by_hand: tuple[tuple[datetime, bool], ...] = ()


@dataclass(frozen=True)
class ThermostatSpec:
    name: str
    rated_w: float
    shed_order: int = 1
    target: float = 21.0
    room: float = 21.0
    outdoor: float = -5.0
    turn_down: float = 3.0
    setback: float | None = None
    lowest_room: float = 16.0
    max_down_min: float = 60
    min_normal_min: float = 15
    power_entity: bool = False
    unavailable: tuple[tuple[datetime, datetime], ...] = ()
    target_by_hand: tuple[tuple[datetime, float], ...] = ()
    mode_by_hand: tuple[tuple[datetime, str], ...] = ()


@dataclass(frozen=True)
class EventSpec:
    start: datetime
    end: datetime
    house_load_w: float


@dataclass(frozen=True)
class MeterSpec:
    interval_s: float = 2.0
    hour_import: bool = True
    clock_offset_s: float = 0.0
    silent_from: datetime | None = None
    month_values: bool = False  # Reports the month's threshold and three peaks (B6).


@dataclass(frozen=True)
class Scenario:
    name: str
    start: datetime
    end: datetime
    tz: ZoneInfo
    hour_budget_kwh: float
    safety_margin_kwh: float = 0.3
    window: timedelta = timedelta(hours=1)
    tick: timedelta = timedelta(seconds=10)
    house_base_w: float = 1000.0
    meter: MeterSpec = MeterSpec()
    chargers: tuple[ChargerSpec, ...] = ()
    circuits: tuple[CircuitSpec, ...] = ()
    at_risk_first: bool = True
    loads: tuple[LoadSpec, ...] = ()
    thermostats: tuple[ThermostatSpec, ...] = ()
    shed_after_pause: bool = False
    dynamic: bool = False
    tariff_steps: tuple[float, ...] = (2.0, 5.0, 10.0, 15.0, 20.0, 25.0)
    ceiling_kwh: float | None = None
    month_history: tuple[tuple[str, float], ...] = ()  # Day peaks before the start.
    addon_saw_month: bool = True  # The addon's stored state already holds the history.
    restart_at: datetime | None = None
    restart_gap_s: float = 0.0
    safety_net: bool = True
    circuit_ttl_min: int = 15
    offline_limit_a: int | None = None
    addon_stops_at: datetime | None = None  # Home Assistant stops for good (U6, U7).
    charger_restarts: tuple[RestartSpec, ...] = ()
    overrides: tuple[OverrideSpec, ...] = ()
    foreign_limits: tuple[ForeignLimitSpec, ...] = ()
    replay: ReplaySpec | None = None
    events: tuple[EventSpec, ...] = ()
    expect: dict[str, Any] = field(default_factory=dict)


def resolve_time(value: Any, start: datetime, tz: ZoneInfo) -> datetime:
    """A time of day ("HH:MM") as the first such moment at or after ``start``, or an ISO time."""
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=tz)
    text = str(value)
    if "T" in text or "-" in text:
        moment = datetime.fromisoformat(text)
        return moment if moment.tzinfo else moment.replace(tzinfo=tz)
    clock = time.fromisoformat(text)
    local_start = start.astimezone(tz)
    candidate = datetime.combine(local_start.date(), clock, tzinfo=tz)
    if candidate < local_start:
        candidate = datetime.combine(local_start.date() + timedelta(days=1), clock, tzinfo=tz)
    return candidate


def _car(data: dict[str, Any], start: datetime, tz: ZoneInfo) -> CarSpec:
    return CarSpec(
        capacity_kwh=float(data["capacity_kwh"]),
        charge=float(data["charge"]),
        target=float(data.get("target", 80)),
        ready_by=resolve_time(data["ready_by"], start, tz) if "ready_by" in data else None,
        plug_in=resolve_time(data["plug_in"], start, tz) if "plug_in" in data else None,
        unplug=resolve_time(data["unplug"], start, tz) if "unplug" in data else None,
        max_current_a=int(data.get("max_current_a", 32)),
        phases=int(data.get("phases", 3)),
        efficiency=float(data.get("efficiency", 0.9)),
        reports_soc=bool(data.get("reports_soc", True)),
        assumed=float(data.get("assumed", 40)),
        not_before=time.fromisoformat(str(data["not_before"])) if "not_before" in data else None,
    )


def _windows(items: Any, start: datetime, tz: ZoneInfo) -> tuple[tuple[datetime, datetime], ...]:
    out = []
    for item in items or []:
        at = resolve_time(item["at"], start, tz)
        out.append((at, at + timedelta(minutes=float(item["for_minutes"]))))
    return tuple(out)


def _load(data: dict[str, Any], start: datetime, tz: ZoneInfo, index: int) -> LoadSpec:
    cycle = data.get("cycle", {})
    return LoadSpec(
        name=str(data["name"]),
        rated_w=float(data["rated_w"]),
        shed_order=int(data.get("shed_order", index + 1)),
        power_entity=bool(data.get("power_entity", True)),
        cycle_on_min=float(cycle["on_minutes"]) if cycle else None,
        cycle_off_min=float(cycle["off_minutes"]) if cycle else None,
        min_off_min=float(data.get("min_off_minutes", 5)),
        max_off_min=float(data.get("max_off_minutes", 60)),
        min_on_min=float(data.get("min_on_minutes", 15)),
        unavailable=_windows(data.get("unavailable"), start, tz),
        by_hand=tuple(
            (resolve_time(h["at"], start, tz), bool(h["turned_on"]))
            for h in data.get("by_hand", [])
        ),
    )


def _thermostat(data: dict[str, Any], start: datetime, tz: ZoneInfo, index: int) -> ThermostatSpec:
    return ThermostatSpec(
        name=str(data["name"]),
        rated_w=float(data["rated_w"]),
        shed_order=int(data.get("shed_order", index + 1)),
        target=float(data.get("target", 21)),
        room=float(data.get("room", data.get("target", 21))),
        outdoor=float(data.get("outdoor", -5)),
        turn_down=float(data.get("turn_down", 3)),
        setback=float(data["setback"]) if "setback" in data else None,
        lowest_room=float(data.get("lowest_room", 16)),
        max_down_min=float(data.get("max_down_minutes", 60)),
        min_normal_min=float(data.get("min_normal_minutes", 15)),
        power_entity=bool(data.get("power_entity", False)),
        unavailable=_windows(data.get("unavailable"), start, tz),
        target_by_hand=tuple(
            (resolve_time(h["at"], start, tz), float(h["target"]))
            for h in data.get("target_by_hand", [])
        ),
        mode_by_hand=tuple(
            (resolve_time(h["at"], start, tz), str(h["mode"])) for h in data.get("mode_by_hand", [])
        ),
    )


def _override(data: dict[str, Any], start: datetime, tz: ZoneInfo) -> OverrideSpec:
    at = resolve_time(data["at"], start, tz)
    for kind in ("charge_now", "excluded"):
        if kind in data:
            return OverrideSpec(at, kind, bool(data[kind]), str(data["charger"]))
    if "master" in data:
        return OverrideSpec(at, "master", bool(data["master"]))
    raise ValueError(f"override at {data['at']}: give charge_now, excluded or master")


def _replay(data: dict[str, Any]) -> ReplaySpec:
    unit = str(data.get("unit", "W"))
    if unit not in ("W", "kW"):
        raise ValueError("replay unit must be W or kW")
    return ReplaySpec(
        Path(data["file"]),
        str(data["import"]),
        tuple(str(e) for e in data.get("subtract", [])),
        unit,
    )


def scenario_from_dict(data: dict[str, Any]) -> Scenario:
    """Build a scenario from parsed YAML."""
    tz = ZoneInfo(str(data.get("timezone", DEFAULT_TIMEZONE)))
    start = resolve_time(data["start"], datetime(2000, 1, 1, tzinfo=tz), tz)
    if "end" in data:
        end = resolve_time(data["end"], start, tz)
    else:
        end = start + timedelta(hours=float(data.get("duration_hours", 24)))

    chargers = tuple(
        ChargerSpec(
            name=str(c["name"]),
            phase_mode=PhaseMode(c.get("phase_mode", PhaseMode.THREE.value)),
            voltage=int(c.get("voltage", 230)),
            min_current_a=int(c.get("min_current_a", 6)),
            max_current_a=int(c.get("max_current_a", 16)),
            priority=int(c.get("priority", i + 1)),
            hardware_max_a=int(c.get("hardware_max_a", 32)),
            apply_delay_s=float(c.get("apply_delay_s", 3.0)),
            car=_car(c["car"], start, tz) if c.get("car") else None,
            circuit=str(c["circuit"]) if "circuit" in c else None,
            reports_current=bool(c.get("reports_current", True)),
            phase_switch_s=float(c.get("phase_switch_s", 30)),
            control_mode=ControlMode(c.get("control_mode", ControlMode.FULL.value)),
            service_windows=(
                _windows(c["service_windows"], start, tz) if "service_windows" in c else None
            ),
            charger_type=str(c.get("type", "easee")),
            charge_switch=bool(c.get("charge_switch", True)),
            number_min_a=int(c.get("number_min_a", 6)),
            reports_status=bool(c.get("reports_status", True)),
        )
        for i, c in enumerate(data.get("chargers", []))
    )
    events = []
    for e in data.get("events", []):
        event_start = resolve_time(e["at"], start, tz)
        events.append(
            EventSpec(
                start=event_start,
                end=event_start + timedelta(minutes=float(e["for_minutes"])),
                house_load_w=float(e["house_load_w"]),
            )
        )
    meter_data = data.get("meter", {})
    meter = MeterSpec(
        interval_s=float(meter_data.get("interval_s", 2.0)),
        hour_import=bool(meter_data.get("hour_import", True)),
        clock_offset_s=float(meter_data.get("clock_offset_s", 0.0)),
        silent_from=(
            resolve_time(meter_data["silent_from"], start, tz)
            if "silent_from" in meter_data
            else None
        ),
        month_values=bool(meter_data.get("month_values", False)),
    )
    return Scenario(
        name=str(data["name"]),
        start=start,
        end=end,
        tz=tz,
        hour_budget_kwh=float(data["hour_budget_kwh"]),
        safety_margin_kwh=float(data.get("safety_margin_kwh", 0.3)),
        window=timedelta(minutes=float(data.get("window_minutes", 60))),
        tick=timedelta(seconds=float(data.get("tick_seconds", 10))),
        house_base_w=float(data.get("house_base_w", 1000)),
        meter=meter,
        chargers=chargers,
        circuits=tuple(
            CircuitSpec(str(c["name"]), float(c["rated_current_a"]))
            for c in data.get("circuits", [])
        ),
        at_risk_first=bool(data.get("at_risk_first", True)),
        loads=tuple(_load(d, start, tz, i) for i, d in enumerate(data.get("loads", []))),
        thermostats=tuple(
            _thermostat(d, start, tz, len(data.get("loads", [])) + i)
            for i, d in enumerate(data.get("thermostats", []))
        ),
        shed_after_pause=bool(data.get("shed_after_pause", False)),
        dynamic=bool(data.get("dynamic", False)),
        tariff_steps=tuple(float(x) for x in data.get("tariff_steps", [2, 5, 10, 15, 20, 25])),
        ceiling_kwh=float(data["ceiling_kwh"]) if "ceiling_kwh" in data else None,
        month_history=tuple(
            (str(day), float(kwh)) for day, kwh in dict(data.get("month_history", {})).items()
        ),
        addon_saw_month=bool(data.get("addon_saw_month", True)),
        restart_at=resolve_time(data["restart_at"], start, tz) if "restart_at" in data else None,
        restart_gap_s=float(data.get("restart_gap_s", 0)),
        safety_net=bool(data.get("safety_net", True)),
        circuit_ttl_min=int(data.get("circuit_ttl_minutes", 15)),
        offline_limit_a=int(data["offline_limit_a"]) if "offline_limit_a" in data else None,
        addon_stops_at=(
            resolve_time(data["addon_stops_at"], start, tz) if "addon_stops_at" in data else None
        ),
        overrides=tuple(_override(o, start, tz) for o in data.get("overrides", [])),
        foreign_limits=tuple(
            ForeignLimitSpec(str(f["charger"]), resolve_time(f["at"], start, tz), int(f["limit_a"]))
            for f in data.get("foreign_limits", [])
        ),
        replay=_replay(data["replay"]) if "replay" in data else None,
        charger_restarts=tuple(
            RestartSpec(
                str(r["charger"]), resolve_time(r["at"], start, tz), float(r.get("down_s", 60))
            )
            for r in data.get("charger_restarts", [])
        ),
        events=tuple(events),
        expect=dict(data.get("expect", {})),
    )


def load_scenario(path: Path) -> Scenario:
    """Read one scenario file."""
    with path.open(encoding="utf-8") as handle:
        data = yaml.safe_load(handle)
    if "replay" in data:  # The history file is found next to the scenario file.
        data["replay"] = {**data["replay"], "file": str(path.parent / data["replay"]["file"])}
    return scenario_from_dict(data)


def slug(name: str) -> str:
    """A name as an id: "Høyre lader" is "h_yre_lader"."""
    return re.sub(r"[^a-z0-9]+", "_", name.lower()).strip("_")
