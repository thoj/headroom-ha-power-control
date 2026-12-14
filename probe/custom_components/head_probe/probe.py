"""Runtime of the Headroom probe: meter, Easee, control-like step, storage and summaries.

Everything the probe learns ends up in summaries(), which feeds the diagnostic sensors
(one per question, plus the circuit summary), the "Log probe report" button and the
diagnostics download. Every charger (the one picked in setup and each charger subentry) is
watched, and their states go into a timeline that survives restarts (timeline.py).
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections import Counter, deque
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from functools import partial
from typing import Any

from homeassistant.config_entries import ConfigEntry, ConfigSubentry
from homeassistant.const import EVENT_HOMEASSISTANT_STOP, STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.core import (
    Event,
    EventStateChangedData,
    EventStateReportedData,
    HomeAssistant,
    State,
    callback,
)
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.event import (
    async_track_state_change_event,
    async_track_state_report_event,
    async_track_time_interval,
)
from homeassistant.helpers.service import async_get_all_descriptions
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .circuit import CircuitAnalysis, SplitTest, is_charging
from .const import (
    CIRCUIT_RATED_DEFAULT_A,
    CONF_BUDGET,
    CONF_CHARGER,
    CONF_HOUR,
    CONF_POWER,
    CONF_SOC,
    CONF_TTL,
    DEFAULT_BUDGET,
    DIAG_EVERY_S,
    DOMAIN,
    ENERGY_UNITS,
    EVENT_CARD_LOADED,
    FRESHNESS_ROLES,
    POWER_UNITS,
    READBACK_WINDOW_S,
    STEP_INTERVAL,
    STORAGE_VERSION,
    SUBENTRY_CHARGER,
    TIMELINE_ROLES,
)
from .easee import (
    ALLOWED_SERVICES,
    EASEE_DOMAIN,
    FORBIDDEN_SERVICES,
    SERVICE_ACTION_COMMAND,
    SERVICE_CIRCUIT_DYNAMIC_LIMIT,
    SERVICE_DYNAMIC_LIMIT,
    TARGET_STYLES,
    ForbiddenEaseeCallError,
    async_call_easee,
    build_call,
    charger_id_of,
    describe_device_entities,
)
from .foreign import ForeignLimits, probe_calls
from .freshness import Freshness
from .pause import PauseTest
from .phase import PhaseSwitchTest
from .plugin import PluginLimits, probe_send_windows
from .resume import ResumeOrderTest
from .session import ChargerSessions
from .timeline import UNUSABLE, Timeline
from .zero import ZeroLimitTest, smart_charging_entity

_LOGGER = logging.getLogger(__name__)

type ProbeConfigEntry = ConfigEntry[Probe]

QUESTIONS: dict[str, str] = {
    "q1": "Can the integration call the Easee actions for a charger picked in setup, "
    "and how is that charger named in the call?",
    "q2": "Which Easee entities give status, power and the reported limit, "
    "and how fast do they update?",
    "q3": "How often do the meter entities update, and is the hour import entity usable as it is?",
    "q4": "Does a setup flow with entity pickers filtered by unit work as planned?",
    "q5": "Which Home Assistant mechanism lets chargers, cars and loads be added and removed "
    "without a restart?",
    "q6": "How is state stored so that it survives a restart?",
    "q7": "Can the control step run every 10 seconds, and on every meter update, "
    "without slowing Home Assistant?",
    "q8": "Can the integration serve a one-line test card and register it by itself, "
    "so it shows up in the card picker?",
    "circuit": "With two chargers on one circuit, how is the current split, and does the sum "
    "stay within the circuit rating?",
    "pause": "After a charger is paused with easee.action_command, which status does Easee "
    "report, and how fast do status and power follow pause and resume?",
    "status": "Which status values, and which reasons for no current while not charging, does "
    "each Easee charger report, and for how long?",
    "freshness": "How often do charger power, current and session energy update while "
    "charging, counting same-value writes (last_reported)?",
    "session": "When does each charger's session energy reset, and does it match the "
    "integral of charger power?",
    "soc": "How often do the car state of charge sensors update, and should the 6 hour "
    "freshness rule use last_changed or last_reported?",
    "phase_switch": "When the circuit dynamic limit drops to one phase and comes back, how "
    "fast does each charger switch phases, does charging stop, and does it resume?",
    "zero_limit": "Does Easee accept a 0 A charger dynamic limit, what does the charger report "
    "at 0 A, and does charging start again by itself when the limit comes back?",
    "resume_order": "When a charger dynamic limit is sent right after the easee.action_command "
    "resume call returns, does it survive, or does the 32 A Easee sets on resume win?",
    "plugin_limits": "What sets the charger dynamic limit right after plug-in, and to what?",
    "foreign_limits": "Who else changes the charger dynamic limit, and when, at any time of day?",
}
# Answer sensor names for the keys that are not Q1 to Q8.
TITLES: dict[str, str] = {
    "circuit": "Circuit",
    "pause": "Pause test",
    "status": "Status values",
    "freshness": "Power freshness",
    "session": "Session energy",
    "soc": "Car SoC",
    "phase_switch": "Phase switch test",
    "zero_limit": "0 A limit test",
    "resume_order": "Resume order test",
    "plugin_limits": "Plug-in limits",
    "foreign_limits": "Limit changes by others",
}

MAIN = "main"  # key of the charger picked in setup; subentry chargers use the subentry id


class Stats:
    """Running min/avg/max of a series of numbers."""

    def __init__(self) -> None:
        """Start empty."""
        self.count = 0
        self.total = 0.0
        self.min = float("inf")
        self.max = float("-inf")
        self.last = 0.0

    def add(self, value: float) -> None:
        """Add one sample."""
        self.count += 1
        self.total += value
        self.min = min(self.min, value)
        self.max = max(self.max, value)
        self.last = value

    def as_dict(self, scale: float = 1.0) -> dict[str, float | int]:
        """Return the summary, multiplied by scale (e.g. 1000 for ms)."""
        if not self.count:
            return {"count": 0}
        return {
            "count": self.count,
            "min": round(self.min * scale, 3),
            "avg": round(self.total / self.count * scale, 3),
            "max": round(self.max * scale, 3),
            "last": round(self.last * scale, 3),
        }

    def short(self, scale: float = 1.0, unit: str = "s") -> str:
        """Return 'min/avg/max unit (n)'."""
        if not self.count:
            return "no data"
        avg = self.total / self.count
        return (
            f"{self.min * scale:.1f}/{avg * scale:.1f}/{self.max * scale:.1f} {unit} "
            f"(n={self.count})"
        )


class Interval:
    """Time between ticks."""

    def __init__(self) -> None:
        """Start empty."""
        self.stats = Stats()
        self._last: float | None = None

    def tick(self, now: float) -> None:
        """Record one event at monotonic time now."""
        if self._last is not None:
            self.stats.add(now - self._last)
        self._last = now


def _num(value: Any) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _scaled(state: State | None, units: dict[str, float]) -> float | None:
    """Return the state as a number in W or kWh, or None if unusable."""
    if state is None or state.state in (STATE_UNKNOWN, STATE_UNAVAILABLE):
        return None
    factor = units.get(state.attributes.get("unit_of_measurement", ""))
    value = _num(state.state)
    if factor is None or value is None:
        return None
    return value * factor


def hour_floor(moment: datetime) -> datetime:
    """Return the start of the local clock hour containing moment, in UTC."""
    local = dt_util.as_local(moment).replace(minute=0, second=0, microsecond=0)
    return dt_util.as_utc(local)


@dataclass(eq=False)
class Charger:
    """One watched Easee charger: its entities, role guesses and update intervals (Q2)."""

    key: str
    label: str
    device_id: str
    serial: str | None = None
    device: dict[str, Any] = field(default_factory=dict)
    roles: dict[str, str] = field(default_factory=dict)
    entities: list[dict[str, Any]] = field(default_factory=list)
    intervals: dict[str, Interval] = field(default_factory=dict)
    unsubs: list[Callable[[], None]] = field(default_factory=list)

    def state(self, hass: HomeAssistant, role: str) -> State | None:
        """Return the state of the entity with this role, if one was found."""
        entity_id = self.roles.get(role)
        return hass.states.get(entity_id) if entity_id else None

    def number(self, hass: HomeAssistant, role: str) -> float | None:
        """Return the state of the entity with this role as a number."""
        state = self.state(hass, role)
        return _num(state.state) if state else None

    def missing_roles(self) -> dict[str, str | None]:
        """Roles with no enabled entity, and the disabled entity that would fit, if any."""
        disabled = {
            e["role_guess"]: e["entity_id"]
            for e in self.entities
            if e["role_guess"] and e["disabled_by"]
        }
        return {
            role: disabled.get(role)
            for role in (*TIMELINE_ROLES, "voltage")
            if role not in self.roles
        }


class Probe:
    """One probe instance per config entry."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        """Read the configuration. Nothing runs until async_start."""
        self.hass = hass
        self.entry = entry
        self.power_entity: str = entry.data[CONF_POWER]
        self.hour_entity: str | None = entry.data.get(CONF_HOUR)
        self.charger_device_id: str | None = entry.data.get(CONF_CHARGER)
        self.ttl: int = int(entry.options.get(CONF_TTL, 0))
        self.budget: float = float(entry.options.get(CONF_BUDGET, DEFAULT_BUDGET))
        self.store: Store[dict[str, Any]] = Store(
            hass, STORAGE_VERSION, f"{DOMAIN}.{entry.entry_id}"
        )
        domain_data = hass.data.setdefault(DOMAIN, {})
        self.global_info: dict[str, Any] = domain_data.setdefault("info", {})
        self.changes: deque[dict[str, Any]] = domain_data.setdefault("changes", deque(maxlen=20))

        self.saved: dict[str, Any] = {}
        self.restore_info: dict[str, Any] = {}
        self.saves = 0
        self._unsubs: list[Callable[[], None]] = []
        self.fast_listeners: list[Callable[[], None]] = []
        self.slow_listeners: list[Callable[[], None]] = []
        self._diag_last = 0.0
        self.snapshot: dict[str, Any] = {}
        self.subentry_adders: list[Callable[[ConfigSubentry], None]] = []
        self._summary_cache: tuple[float, dict[str, dict[str, Any]]] | None = None

        # Meter (Q3) and projection.
        meters = [e for e in (self.power_entity, self.hour_entity) if e]
        self.meter_entities = meters
        self.meter_changed = {e: Interval() for e in meters}
        self.meter_reported = {e: Interval() for e in meters}
        self.meter_any = {e: Interval() for e in meters}
        self.power_w: float | None = None
        self.hour_kwh: float | None = None
        self.hour_kwh_at: datetime | None = None
        self.hour_start = hour_floor(dt_util.utcnow())
        self.integrated_kwh = 0.0
        self._last_int: datetime | None = None
        self.hour_source = "integrated"
        self.projected_kwh: float | None = None
        self.would_set_a: int | None = None
        self.hour_resets: deque[dict[str, Any]] = deque(maxlen=24)
        self.hour_compare: deque[dict[str, Any]] = deque(maxlen=24)
        self.hour_diff = Stats()
        self._pending_reported: float | None = None
        self.unusable: Counter[str] = Counter()

        # Easee (Q1, Q2): the charger picked in setup (key MAIN) and every charger subentry.
        self.chargers: dict[str, Charger] = {}
        self.easee_services: dict[str, bool] = {}
        self.limit_fields: list[str] = []
        self.target_style: str | None = None
        # Kept in hass.data so that Q1 and Q2 survive a reload (not a restart).
        self.calls: deque[dict[str, Any]] = domain_data.setdefault("calls", deque(maxlen=30))
        self.pending: dict[str, dict[str, Any]] = {}  # charger key -> open read-back
        self.readbacks: deque[dict[str, Any]] = domain_data.setdefault(
            "readbacks", deque(maxlen=30)
        )
        self.last_set: float | None = None

        # Two-car session: timeline, circuit summary and the manual split test.
        self.timeline = Timeline(hass, entry.entry_id)
        self.analysis = CircuitAnalysis(self.timeline, self.circuit_rating)
        self.split = SplitTest(self)
        # Step 2 checks: pause/resume test, status values, freshness, session energy, SoC.
        self.sessions = ChargerSessions(self.timeline)
        self.pause = PauseTest(self)
        self.freshness: dict[str, Freshness] = {}
        self.soc_entities: list[str] = list(entry.options.get(CONF_SOC) or [])
        self.action_command_fields: list[str] = []
        self.action_command_options: list[str] | None = None
        # Phase switch test: circuit dynamic limit to one phase and back (manual only).
        self.phase = PhaseSwitchTest(self)
        self.circuit_limit_fields: list[str] = []
        # 0 A limit test: charger dynamic limit to 0 A and back (manual only).
        self.zero = ZeroLimitTest(self)
        # Resume order test: pause, resume plus a limit at once, limit back (manual only).
        self.resume = ResumeOrderTest(self)
        # Plug-in limits: dynamic limit changes after each plug-in (passive).
        self.plugins = PluginLimits(self.timeline)
        # Limit changes by others: every dynamic limit change the probe did not make (passive).
        self.foreign = ForeignLimits(self.timeline)
        self.timeline.providers["freshness"] = lambda: {
            e: f.to_store() for e, f in self.freshness.items()
        }

        # Step timing (Q7).
        self.step_calc = Stats()
        self.step_total = Stats()
        self.loop_lag = Stats()
        self.timer_drift = Stats()
        self.triggers: Counter[str] = Counter()
        self._last_timer: float | None = None
        self._lag_handle: asyncio.TimerHandle | None = None
        self._lag_expected = 0.0

    # ------------------------------------------------------------------ lifecycle

    async def async_start(self) -> None:
        """Restore state, discover the chargers and start listening."""
        await self._async_restore()
        await self.timeline.async_load()
        self.split.warn_if_interrupted()
        self.pause.restore()
        self.phase.restore()
        self.zero.restore()
        self.resume.restore()
        samples = list(self.timeline.samples)
        self.analysis.replay(samples)
        self.sessions.replay(samples)
        self.plugins.replay(samples)
        self.foreign.replay(samples)
        self.timeline.listeners += [
            self.analysis.feed,
            self.sessions.feed,
            self.plugins.feed,
            self.foreign.feed,
        ]
        self.timeline.marker("start")
        hass = self.hass
        self.timeline.register(self.power_entity, None, "meter_power")
        self._timeline_add(self.power_entity, hass.states.get(self.power_entity), initial=True)
        await self._async_setup_easee()
        self._setup_soc()
        self.subentry_adders.append(self.add_subentry)
        for entity_id in self.meter_entities:
            self._read_meter(entity_id, hass.states.get(entity_id))
        self._unsubs += [
            hass.bus.async_listen(EVENT_HOMEASSISTANT_STOP, self._on_ha_stop),
            async_track_state_change_event(hass, self.meter_entities, self._on_meter_change),
            async_track_state_report_event(hass, self.meter_entities, self._on_meter_report),
            async_track_time_interval(
                hass, self._on_timer, STEP_INTERVAL, name=f"{DOMAIN} step", cancel_on_shutdown=True
            ),
            hass.bus.async_listen(EVENT_CARD_LOADED, self._on_card_loaded),
        ]
        loop = hass.loop
        self._lag_expected = loop.time() + 1.0
        self._lag_handle = loop.call_at(self._lag_expected, self._lag_tick)
        self.step("start")

    async def async_stop(self) -> None:
        """Abort the manual tests (each restores what it changed), stop listening, write the
        stores (Q6)."""
        await self.resume.async_stop("unload")
        await self.zero.async_stop("unload")
        await self.phase.async_stop("unload")
        await self.pause.async_stop("unload")
        await self.split.async_stop("unload")
        for unsub in self._unsubs:
            unsub()
        self._unsubs.clear()
        for charger in self.chargers.values():
            for unsub in charger.unsubs:
                unsub()
            charger.unsubs.clear()
        if self._lag_handle:
            self._lag_handle.cancel()
        self._advance(dt_util.utcnow())
        self._close_readback()
        self.saved["previous_run"] = {k: v["answer"] for k, v in self.summaries().items()}
        self.timeline.marker("stop")
        await self.timeline.async_save()
        await self.store.async_save(self._data())

    async def _on_ha_stop(self, _event: Event) -> None:
        """Home Assistant does not unload entries when it stops: restore and save here."""
        await self.resume.async_stop("Home Assistant stopping")
        await self.zero.async_stop("Home Assistant stopping")
        await self.phase.async_stop("Home Assistant stopping")
        await self.pause.async_stop("Home Assistant stopping")
        await self.split.async_stop("Home Assistant stopping")
        self.timeline.marker("stop")
        await self.timeline.async_save()

    # ------------------------------------------------------------------ storage (Q6)

    async def _async_restore(self) -> None:
        t0 = time.perf_counter()
        data = await self.store.async_load() or {}
        load_ms = (time.perf_counter() - t0) * 1000
        self.saved = dict(data)
        self.saved["loads"] = int(data.get("loads", 0)) + 1
        self.target_style = data.get("target_style")
        restored = None
        if (start := dt_util.parse_datetime(str(data.get("hour_start", "")))) == self.hour_start:
            self.integrated_kwh = float(data.get("integrated_kwh", 0.0))
            restored = self.integrated_kwh
        saved_at = dt_util.parse_datetime(str(data.get("saved_at", "")))
        self.restore_info = {
            "store_key": self.store.key,
            "found": bool(data),
            "load_ms": round(load_ms, 2),
            "loads": self.saved["loads"],
            "saved_at": data.get("saved_at"),
            "gap_s": round((dt_util.utcnow() - saved_at).total_seconds(), 1) if saved_at else None,
            "stored_hour": start.isoformat() if start else None,
            "restored_hour_kwh": restored,
        }
        _LOGGER.info("Q6 restore: %s", self.restore_info)
        self._schedule_save()

    @callback
    def _data(self) -> dict[str, Any]:
        self.saves += 1
        return {
            **self.saved,
            "hour_start": self.hour_start.isoformat(),
            "integrated_kwh": round(self.integrated_kwh, 6),
            "target_style": self.target_style,
            "saved_at": dt_util.utcnow().isoformat(),
        }

    @callback
    def _schedule_save(self) -> None:
        # Written 30 s after the last change, and on Home Assistant's final write at stop.
        self.store.async_delay_save(self._data, 30)

    # ------------------------------------------------------------------ meter (Q3)

    @callback
    def _read_meter(self, entity_id: str, state: State | None) -> None:
        if entity_id == self.power_entity:
            self._advance(dt_util.utcnow())
            self.power_w = _scaled(state, POWER_UNITS)
            if self.power_w is None:
                self.unusable[entity_id] += 1
            return
        value = _scaled(state, ENERGY_UNITS)
        if value is None:
            self.unusable[entity_id] += 1
            return
        prev, self.hour_kwh = self.hour_kwh, value
        self.hour_kwh_at = dt_util.utcnow()
        if prev is None or value >= prev - 1e-6:
            return
        now = dt_util.utcnow()
        since = (now - hour_floor(now)).total_seconds()
        lag = since if since < 1800 else since - 3600
        self.hour_resets.append(
            {"at": now.isoformat(), "lag_s": round(lag, 1), "before_kwh": prev, "after_kwh": value}
        )
        _LOGGER.info(
            "Q3 hour entity reset %.1f s from the hour boundary (%s -> %s)", lag, prev, value
        )
        if lag >= 0 and self.hour_compare and self.hour_compare[-1].get("reported_kwh") is None:
            rec = self.hour_compare[-1]
            rec["reported_kwh"] = prev
            rec["diff_kwh"] = round(prev - rec["integrated_kwh"], 4)
        else:
            self._pending_reported = prev

    @callback
    def _on_meter_change(self, event: Event[EventStateChangedData]) -> None:
        entity_id = event.data["entity_id"]
        now = time.monotonic()
        self.meter_changed[entity_id].tick(now)
        self.meter_any[entity_id].tick(now)
        self._read_meter(entity_id, event.data["new_state"])
        self._timeline_add(entity_id, event.data["new_state"])
        self.step("meter_changed")

    @callback
    def _on_meter_report(self, event: Event[EventStateReportedData]) -> None:
        # Same value written again: no state_changed event, only state_reported.
        entity_id = event.data["entity_id"]
        now = time.monotonic()
        self.meter_reported[entity_id].tick(now)
        self.meter_any[entity_id].tick(now)
        self.step("meter_reported")

    @callback
    def _advance(self, now: datetime) -> None:
        """Integrate power up to now, closing clock hours on the way (M3)."""
        last, self._last_int = self._last_int, now
        if now - self.hour_start > timedelta(hours=2):
            self.hour_start, self.integrated_kwh = hour_floor(now), 0.0
            return
        while True:
            hour_end = self.hour_start + timedelta(hours=1)
            if last is not None and self.power_w is not None:
                seg_end = min(now, hour_end)
                if seg_end > last:
                    self.integrated_kwh += (
                        self.power_w / 1000 * (seg_end - last).total_seconds() / 3600
                    )
            if now < hour_end:
                return
            self._finish_hour()
            last = hour_end if last is not None else None

    @callback
    def _finish_hour(self) -> None:
        rec: dict[str, Any] = {
            "hour": dt_util.as_local(self.hour_start).isoformat(),
            "integrated_kwh": round(self.integrated_kwh, 4),
            "reported_kwh": self._pending_reported,
        }
        if self._pending_reported is not None:
            rec["diff_kwh"] = round(self._pending_reported - self.integrated_kwh, 4)
        self._pending_reported = None
        self.hour_compare.append(rec)
        _LOGGER.info("Q3 hour finished: %s", rec)
        self.hour_start += timedelta(hours=1)
        self.integrated_kwh = 0.0
        self._schedule_save()

    def hour_energy(self) -> tuple[float, str]:
        """Return energy used so far this hour and where it came from."""
        if (
            self.hour_kwh is not None
            and self.hour_kwh_at is not None
            and self.hour_kwh_at >= self.hour_start
        ):
            return self.hour_kwh, "hour entity"
        return self.integrated_kwh, "integrated power"

    # ------------------------------------------------------------------ step (Q7)

    @callback
    def step(self, source: str) -> None:
        """Do what a control step would do, but never send anything to the charger."""
        t0 = time.perf_counter()
        now = dt_util.utcnow()
        self._advance(now)
        energy, self.hour_source = self.hour_energy()
        remaining_h = max(0.0, (self.hour_start + timedelta(hours=1) - now).total_seconds() / 3600)
        self.projected_kwh = energy + (self.power_w or 0.0) / 1000 * remaining_h
        if self.hour_source == "hour entity" and (now - self.hour_start).total_seconds() > 120:
            self.hour_diff.add(self.integrated_kwh - energy)
        headroom_kw = (self.budget - self.projected_kwh) / max(remaining_h, 1 / 60)
        charger_kw = (_scaled(self._role_state("power"), POWER_UNITS) or 0.0) / 1000
        self.would_set_a = int(min(32, max(0, (charger_kw + headroom_kw) * 1000 / (3 * 230))))
        for key, pending in list(self.pending.items()):
            if time.monotonic() - pending["t0"] > READBACK_WINDOW_S:
                self._close_readback(key)
        t1 = time.perf_counter()
        for listener in self.fast_listeners:
            listener()
        if time.monotonic() - self._diag_last >= DIAG_EVERY_S:
            self._diag_last = time.monotonic()
            for listener in self.slow_listeners:
                listener()
        t2 = time.perf_counter()
        self.step_calc.add(t1 - t0)
        self.step_total.add(t2 - t0)
        self.triggers[source] += 1

    async def _on_timer(self, _now: datetime) -> None:
        mono = time.monotonic()
        if self._last_timer is not None:
            self.timer_drift.add(mono - self._last_timer - STEP_INTERVAL.total_seconds())
        self._last_timer = mono
        self.step("timer")

    @callback
    def _lag_tick(self) -> None:
        loop = self.hass.loop
        now = loop.time()
        self.loop_lag.add(now - self._lag_expected)
        self._lag_expected = now + 1.0
        self._lag_handle = loop.call_at(self._lag_expected, self._lag_tick)

    # ------------------------------------------------------------------ Easee (Q1, Q2)

    async def _async_setup_easee(self) -> None:
        hass = self.hass
        self.easee_services = {
            s: hass.services.has_service(EASEE_DOMAIN, s)
            for s in (*sorted(ALLOWED_SERVICES), *sorted(FORBIDDEN_SERVICES), "action_command")
        }
        descriptions = await async_get_all_descriptions(hass)
        easee = descriptions.get(EASEE_DOMAIN, {})
        fields = easee.get(SERVICE_DYNAMIC_LIMIT, {}).get("fields", {})
        self.limit_fields = sorted(fields)
        command_fields = easee.get(SERVICE_ACTION_COMMAND, {}).get("fields", {})
        self.action_command_fields = sorted(command_fields)
        self.circuit_limit_fields = sorted(
            easee.get(SERVICE_CIRCUIT_DYNAMIC_LIMIT, {}).get("fields", {})
        )
        select = (
            command_fields.get(SERVICE_ACTION_COMMAND, {}).get("selector", {}).get("select") or {}
        )
        if options := select.get("options"):
            self.action_command_options = [
                o["value"] if isinstance(o, dict) else str(o) for o in options
            ]
        _LOGGER.info(
            "Q1 easee services %s, set_charger_dynamic_limit fields %s, action_command fields "
            "%s, options %s, set_circuit_dynamic_limit fields %s",
            self.easee_services,
            self.limit_fields,
            self.action_command_fields,
            self.action_command_options,
            self.circuit_limit_fields,
        )
        if self.charger_device_id:
            self._add_charger(MAIN, self.charger_device_id, None)
        for subentry in self.entry.subentries.values():
            self.add_subentry(subentry)
        self._capture_initial_limit()

    @callback
    def add_subentry(self, subentry: ConfigSubentry) -> None:
        """Watch a charger subentry. Also called for subentries added at runtime."""
        if subentry.subentry_type == SUBENTRY_CHARGER:
            self._add_charger(subentry.subentry_id, subentry.data.get(CONF_CHARGER), subentry.title)

    @callback
    def _add_charger(self, key: str, device_id: str | None, title: str | None) -> None:
        hass = self.hass
        if not device_id:
            return
        if any(c.device_id == device_id for c in self.chargers.values()):
            _LOGGER.info("Q2 charger %s (%s) is already watched", title or key, device_id)
            return
        device = dr.async_get(hass).async_get(device_id)
        serial = charger_id_of(device)
        label = (device.name_by_user or device.name) if device else None
        label = label or title or key
        if any(c.label == label for c in self.chargers.values()):
            label = f"{label} ({key[:6]})"
        roles, entities = describe_device_entities(hass, device_id, serial)
        charger = Charger(key, label, device_id, serial, roles=roles, entities=entities)
        if device:
            charger.device = {
                "name": device.name_by_user or device.name,
                "manufacturer": device.manufacturer,
                "model": device.model,
                "identifiers": sorted(list(i) for i in device.identifiers),
                "via_device_id": device.via_device_id,
            }
        self.chargers[key] = charger
        _LOGGER.info(
            "Q2 watching charger %s (%s, charger_id %s), role guesses %s, missing %s",
            label,
            key,
            serial,
            roles,
            charger.missing_roles(),
        )
        for info in entities:
            _LOGGER.debug("Q2 easee entity of %s: %s", label, info)
        for role in TIMELINE_ROLES:
            if entity_id := roles.get(role):
                self.timeline.register(entity_id, label, role)
                self._timeline_add(entity_id, hass.states.get(entity_id), initial=True)
        if smart := smart_charging_entity(charger):  # for the plug-in limits summary
            self.timeline.register(smart, label, "smart_charging")
            self._timeline_add(smart, hass.states.get(smart), initial=True)
        fresh = []
        for role in FRESHNESS_ROLES:
            if entity_id := roles.get(role):
                self._add_freshness(entity_id, label, role)
                fresh.append(entity_id)
        if ids := [e["entity_id"] for e in entities]:
            charger.unsubs.append(
                async_track_state_change_event(hass, ids, partial(self._on_easee_change, charger))
            )
        if fresh:
            charger.unsubs.append(
                async_track_state_report_event(hass, fresh, partial(self._on_easee_report, charger))
            )

    @callback
    def _add_freshness(self, entity_id: str, label: str | None, role: str) -> None:
        if entity_id not in self.freshness:
            fresh = Freshness(entity_id, label, role)
            fresh.restore(self.timeline.loaded.get("freshness", {}).get(entity_id))
            self.freshness[entity_id] = fresh

    @callback
    def _setup_soc(self) -> None:
        """Watch the car state of charge sensors picked in the options."""
        hass = self.hass
        for entity_id in self.soc_entities:
            self.timeline.register(entity_id, None, "car_soc")
            self._timeline_add(entity_id, hass.states.get(entity_id), initial=True)
            self._add_freshness(entity_id, None, "car_soc")
        if self.soc_entities:
            self._unsubs += [
                async_track_state_change_event(hass, self.soc_entities, self._on_soc_change),
                async_track_state_report_event(hass, self.soc_entities, self._on_soc_report),
            ]

    def charging(self, charger: Charger) -> bool:
        """True while the charger's status says charging."""
        state = charger.state(self.hass, "status")
        return state is not None and is_charging(state.state)

    def any_charging(self) -> bool:
        """True while any watched charger is charging (a car's SoC should move then)."""
        return any(self.charging(c) for c in self.chargers.values())

    @callback
    def _fresh(self, entity_id: str, new: State | None, *, changed: bool, charging: bool) -> None:
        if (fresh := self.freshness.get(entity_id)) is not None and new is not None:
            fresh.update(
                dt_util.utcnow().timestamp(),
                changed=changed,
                usable=new.state not in UNUSABLE,
                charging=charging,
            )

    @callback
    def _on_easee_report(self, charger: Charger, event: Event[EventStateReportedData]) -> None:
        # The same value written again: last_reported moves, last_changed does not.
        entity_id = event.data["entity_id"]
        self._fresh(
            entity_id, event.data["new_state"], changed=False, charging=self.charging(charger)
        )

    @callback
    def _on_soc_change(self, event: Event[EventStateChangedData]) -> None:
        old, new = event.data["old_state"], event.data["new_state"]
        self._timeline_add(event.data["entity_id"], new)
        changed = old is None or new is None or old.state != new.state
        self._fresh(event.data["entity_id"], new, changed=changed, charging=self.any_charging())

    @callback
    def _on_soc_report(self, event: Event[EventStateReportedData]) -> None:
        entity_id = event.data["entity_id"]
        self._fresh(entity_id, event.data["new_state"], changed=False, charging=self.any_charging())

    @callback
    def remove_charger(self, key: str) -> None:
        """Stop watching a deleted charger subentry. Its timeline samples are kept."""
        if (charger := self.chargers.pop(key, None)) is None:
            return
        for unsub in charger.unsubs:
            unsub()
        charger.unsubs.clear()
        self._close_readback(key)
        self.split.abort(f"charger {charger.label} was removed")
        if self.pause.charger is charger:
            self.pause.abort(f"charger {charger.label} was removed")
        if charger in self.phase.chargers:
            self.phase.abort(f"charger {charger.label} was removed")
        if self.zero.charger is charger:
            self.zero.abort(f"charger {charger.label} was removed")
        if self.resume.charger is charger:
            self.resume.abort(f"charger {charger.label} was removed")
        _LOGGER.info("Q2 stopped watching charger %s", charger.label)

    def split_pair(self) -> list[Charger]:
        """The two chargers the split test uses: the one picked in setup, then the first
        charger subentry."""
        return list(self.chargers.values())[:2]

    def split_style(self) -> str:
        """How the split test names a charger: the style Q1 settled on, else device_id."""
        return self.target_style or "device_id"

    @property
    def main(self) -> Charger | None:
        """The charger picked in setup."""
        return self.chargers.get(MAIN)

    @property
    def roles(self) -> dict[str, str]:
        """Role guesses of the charger picked in setup."""
        return self.main.roles if self.main else {}

    @property
    def charger_id(self) -> str | None:
        """Easee serial of the charger picked in setup."""
        return self.main.serial if self.main else None

    @callback
    def _timeline_add(self, entity_id: str, state: State | None, *, initial: bool = False) -> None:
        if initial and state is None:
            return  # not created yet (Easee still starting); its first change is recorded
        self.timeline.add(entity_id, state.state if state else None)

    def circuit_rating(self) -> tuple[float, str]:
        """Return the circuit rating in A from the status attributes, and where it came from."""
        for charger in self.chargers.values():
            if (state := charger.state(self.hass, "status")) is None:
                continue
            for name, value in state.attributes.items():
                if name.lower() in ("circuit_ratedcurrent", "circuit_rated_current") and (
                    rated := _num(value)
                ):
                    return rated, f"{state.entity_id} {name}"
        return CIRCUIT_RATED_DEFAULT_A, "default, not in the status attributes"

    def circuit_ids(self) -> dict[str, Any]:
        """Return each charger's circuit id from its status attributes, if shown."""
        ids: dict[str, Any] = {}
        for charger in self.chargers.values():
            if (state := charger.state(self.hass, "status")) is None:
                continue
            for name, value in state.attributes.items():
                if name.lower() in ("circuit_id", "circuitid"):
                    ids[charger.label] = value
        return ids

    def _role_state(self, role: str) -> State | None:
        return self.main.state(self.hass, role) if self.main else None

    def reported_limit(self) -> float | None:
        """Return the dynamic limit the charger picked in setup reports, if found."""
        return self.main.number(self.hass, "dynamic_limit") if self.main else None

    @callback
    def _capture_initial_limit(self) -> None:
        if "initial_limit" in self.saved or (value := self.reported_limit()) is None:
            return
        self.saved["initial_limit"] = {
            "value": value,
            "entity_id": self.roles["dynamic_limit"],
            "at": dt_util.utcnow().isoformat(),
        }
        _LOGGER.warning("Initial charger dynamic limit is %s A. Restore it after probing", value)
        self._schedule_save()

    @callback
    def _on_easee_change(self, charger: Charger, event: Event[EventStateChangedData]) -> None:
        entity_id, new = event.data["entity_id"], event.data["new_state"]
        now = time.monotonic()
        charger.intervals.setdefault(entity_id, Interval()).tick(now)
        self._timeline_add(entity_id, new)
        if entity_id in self.freshness:
            old = event.data["old_state"]
            changed = old is None or new is None or old.state != new.state
            self._fresh(entity_id, new, changed=changed, charging=self.charging(charger))
        if charger.key == MAIN and entity_id == charger.roles.get("dynamic_limit"):
            self._capture_initial_limit()
        if entity_id == charger.roles.get("status"):
            self.split.on_status(charger, new)
        pending = self.pending.get(charger.key)
        if pending is None or new is None:
            return
        delay = round(now - pending["t0"], 2)
        pending["first_change"].setdefault(entity_id, {"delay_s": delay, "state": new.state})
        value = _num(new.state)
        if (
            pending.get("readback_s") is None
            and entity_id == charger.roles.get("dynamic_limit")
            and value is not None
            and abs(value - pending["value"]) < 0.05
        ):
            pending["readback_s"] = delay
            _LOGGER.info("Q2 read-back: %s showed %s A after %.2f s", entity_id, value, delay)
            self.step("readback")

    @callback
    def _close_readback(self, key: str | None = None) -> None:
        for k in [key] if key else list(self.pending):
            if (pending := self.pending.pop(k, None)) is not None:
                self.readbacks.append(pending)
                _LOGGER.info("Q2 read-back window closed: %s", pending)

    async def async_set_limit(
        self,
        current: float,
        styles: Iterable[str] | None = None,
        *,
        test_all: bool = False,
        charger: Charger | None = None,
        use_ttl: bool = True,
    ) -> list[dict[str, Any]]:
        """Send easee.set_charger_dynamic_limit, trying each way of naming the charger.

        Without charger, the charger picked in setup. use_ttl=False never sends a time to
        live, whatever the options say (the split test).
        """
        charger = charger or self.main
        if charger is None:
            raise HomeAssistantError("No Easee charger was picked in setup")
        is_main = charger.key == MAIN
        if is_main:
            self._capture_initial_limit()
        if styles is None:
            if self.target_style:
                styles = [self.target_style]
            else:
                styles = list(TARGET_STYLES) if is_main else ["device_id"]
        results: list[dict[str, Any]] = []
        chosen: str | None = None
        for style in styles:
            rec: dict[str, Any] = {
                "at": dt_util.utcnow().isoformat(),
                "charger": charger.label,
                "style": style,
            }
            mono = time.monotonic()
            try:
                data, target = build_call(style, charger.device_id, charger.serial)
                data["current"] = current
                if self.ttl and use_ttl:
                    data["time_to_live"] = self.ttl
                rec |= {"data": data, "target": target}
                t0 = time.perf_counter()
                await async_call_easee(self.hass, SERVICE_DYNAMIC_LIMIT, data, target)
            except ForbiddenEaseeCallError:
                raise
            except Exception as err:  # the probe records every way a call can fail
                rec |= {"ok": False, "error": f"{type(err).__name__}: {err}"}
                _LOGGER.warning("Q1 call with %s failed: %s", style, rec)
            else:
                rec |= {"ok": True, "call_ms": round((time.perf_counter() - t0) * 1000, 1)}
                _LOGGER.info("Q1 call with %s worked: %s", style, rec)
                chosen = chosen or style
                self._close_readback(charger.key)
                self.pending[charger.key] = {
                    "charger": charger.label,
                    "value": current,
                    "style": style,
                    "at": rec["at"],
                    "t0": mono,
                    "first_change": {},
                }
            self.calls.append(rec)
            results.append(rec)
            if chosen and not test_all:
                break
        if chosen is None:
            raise HomeAssistantError(f"Every way of naming the charger failed: {results}")
        if is_main:
            self.last_set = current
            if chosen != self.target_style:
                self.target_style = chosen
                self._schedule_save()
        self.step("set_limit")
        return results

    async def async_test_targets(self) -> None:
        """Send the same current once per targeting style (Q1)."""
        value = self.last_set or self.reported_limit()
        if value is None:
            raise HomeAssistantError("Set the limit number once first")
        self.target_style = None
        await self.async_set_limit(value, TARGET_STYLES, test_all=True)

    async def async_restore_initial(self) -> None:
        """Send the dynamic limit seen before the probe changed anything."""
        initial = self.saved.get("initial_limit")
        if not initial:
            raise HomeAssistantError("No initial dynamic limit was captured")
        await self.async_set_limit(float(initial["value"]))

    # ------------------------------------------------------------------ card (Q8)

    @callback
    def _on_card_loaded(self, event: Event) -> None:
        self.saved["card_loads"] = int(self.saved.get("card_loads", 0)) + 1
        self.saved["card_last"] = {"at": dt_util.utcnow().isoformat(), **event.data}
        _LOGGER.info("Q8 card rendered in a browser: %s", event.data)
        self._schedule_save()

    # ------------------------------------------------------------------ summaries

    def summaries(self) -> dict[str, dict[str, Any]]:
        """Return question, short answer and details for each question and the circuit."""
        now = time.monotonic()
        if self._summary_cache and now - self._summary_cache[0] < 1.0:
            return self._summary_cache[1]
        answers = {
            "q1": self._q1(),
            "q2": self._q2(),
            "q3": self._q3(),
            "q4": self._q4(),
            "q5": self._q5(),
            "q6": self._q6(),
            "q7": self._q7(),
            "q8": self._q8(),
            "circuit": self._circuit(),
            "pause": (self.pause.answer(), self.pause.details()),
            "status": (self.sessions.status_answer(), self.sessions.status_details()),
            "freshness": self._freshness(),
            "session": self._session(),
            "soc": self._soc(),
            "phase_switch": (self.phase.answer(), self.phase.details()),
            "zero_limit": (self.zero.answer(), self.zero.details()),
            "resume_order": (self.resume.answer(), self.resume.details()),
            "plugin_limits": self._plugin_limits(),
            "foreign_limits": self._foreign_limits(),
        }
        result = {
            key: {"question": QUESTIONS[key], "answer": answer[:255], "details": details}
            for key, (answer, details) in answers.items()
        }
        self._summary_cache = (now, result)
        return result

    def _q1(self) -> tuple[str, dict[str, Any]]:
        details = {
            "device_id": self.charger_device_id,
            "charger_id": self.charger_id,
            "device": self.main.device if self.main else {},
            "easee_services_present": self.easee_services,
            "set_charger_dynamic_limit_fields": self.limit_fields,
            "action_command_fields": self.action_command_fields,
            "action_command_options": self.action_command_options,
            "set_circuit_dynamic_limit_fields": self.circuit_limit_fields,
            "time_to_live_sent": self.ttl or None,
            "calls": list(self.calls),
        }
        if not self.charger_device_id:
            return "No charger picked", details
        by_style: dict[str, str] = {}
        for call in self.calls:
            by_style[call["style"]] = "ok" if call.get("ok") else call.get("error", "failed")[:60]
        if not by_style:
            return "Not tried yet: set the limit number, then press Test all targets", details
        parts = ", ".join(f"{s}: {r}" for s, r in by_style.items())
        return f"Using {self.target_style}. {parts}", details

    def _q2(self) -> tuple[str, dict[str, Any]]:
        readbacks = [*self.readbacks, *self.pending.values()]
        clean = [{k: v for k, v in r.items() if k != "t0"} for r in readbacks]
        flapping = self.timeline.flapping()
        details: dict[str, Any] = {
            "chargers": {
                c.label: {
                    "key": c.key,
                    "device_id": c.device_id,
                    "charger_id": c.serial,
                    "roles": c.roles,
                    "missing_roles_and_disabled_entity": c.missing_roles(),
                    "update_interval_s": {e: i.stats.as_dict() for e, i in c.intervals.items()},
                    "entities": c.entities,
                }
                for c in self.chargers.values()
            },
            "readbacks": clean,
            "unavailable": {k: v for k, v in flapping.items() if k != "per_entity"},
        }
        if not any(c.roles for c in self.chargers.values()):
            return "No Easee entities found (check charger device and disabled entities)", details
        parts = []
        for c in self.chargers.values():
            words = []
            for role in ("status", "power", "current", "dynamic_limit"):
                entity_id = c.roles.get(role)
                interval = c.intervals.get(entity_id) if entity_id else None
                if entity_id is None:
                    words.append(f"{role} missing")
                elif interval is None or not interval.stats.count:
                    words.append(f"{role} no updates")
                else:
                    st = interval.stats
                    words.append(f"{role} {st.total / st.count:.0f}s/{st.max:.0f}s")
            delays = [
                r["readback_s"]
                for r in readbacks
                if r.get("readback_s") is not None and r.get("charger", c.label) == c.label
            ]
            if delays:
                words.append(f"read-back {min(delays):.1f}-{max(delays):.1f} s")
            parts.append(f"{c.label}: {', '.join(words)}")
        parts.append(
            f"unavailable {flapping['total']}x in {flapping['bursts']} bursts"
            if flapping["total"]
            else "never unavailable"
        )
        return "; ".join(parts), details

    def _q3(self) -> tuple[str, dict[str, Any]]:
        details: dict[str, Any] = {
            "changed_interval_s": {e: i.stats.as_dict() for e, i in self.meter_changed.items()},
            "reported_only_interval_s": {
                e: i.stats.as_dict() for e, i in self.meter_reported.items()
            },
            "any_write_interval_s": {e: i.stats.as_dict() for e, i in self.meter_any.items()},
            "unusable_states": dict(self.unusable),
            "hour_resets": list(self.hour_resets),
            "hours": list(self.hour_compare),
            "integrated_minus_hour_entity_kwh": self.hour_diff.as_dict(),
            "attributes": {
                e: dict(s.attributes) if (s := self.hass.states.get(e)) else None
                for e in self.meter_entities
            },
        }
        parts = [f"power writes {self.meter_any[self.power_entity].stats.short()}"]
        if self.hour_entity:
            parts.append(f"hour writes {self.meter_any[self.hour_entity].stats.short()}")
            if self.hour_resets:
                lags = [r["lag_s"] for r in self.hour_resets]
                parts.append(f"resets {min(lags):.0f}..{max(lags):.0f} s after :00")
            diffs = [h["diff_kwh"] for h in self.hour_compare if "diff_kwh" in h]
            if diffs:
                parts.append(
                    f"hour total minus integrated {min(diffs):+.3f}..{max(diffs):+.3f} kWh"
                )
        else:
            parts.append("no hour entity: integrating power")
        return "; ".join(parts), details

    def _q4(self) -> tuple[str, dict[str, Any]]:
        info = self.global_info.get("pickers", {})
        details = {"pickers": info}
        if not info:
            return "Picker scan not run", details
        p, h, d = info["power"], info["hour"], info["easee_devices"]
        return (
            f"power picker (device_class=power): {p['offered']} offered, "
            f"{p['right_unit_hidden']} with W/kW hidden, {p['offered_wrong_unit']} wrong unit; "
            f"hour picker (include_entities by unit): {h['offered']} offered; "
            f"easee devices: {d}",
            details,
        )

    def _q5(self) -> tuple[str, dict[str, Any]]:
        kinds = Counter(s.subentry_type for s in self.entry.subentries.values())
        details = {
            "mechanism": "config subentries (ConfigFlow.async_get_supported_subentry_types)",
            "subentries": {
                sid: {"type": s.subentry_type, "title": s.title, "data": dict(s.data)}
                for sid, s in self.entry.subentries.items()
            },
            "changes": list(self.changes),
        }
        last = self.changes[-1] if self.changes else None
        text = f"{len(self.entry.subentries)} subentries {dict(kinds)}"
        if last:
            text += f"; last change {last['change']} applied by {last['how']} in {last['ms']} ms"
        else:
            text += "; add or delete a charger, car or load on the integration page"
        return text, details

    def _q6(self) -> tuple[str, dict[str, Any]]:
        info = self.restore_info
        details = {**info, "writes_this_run": self.saves, "stored": self.saved}
        if not info.get("found"):
            return f"Store {info.get('store_key')} empty at start (first run)", details
        return (
            f"Store {info['store_key']}: load {info['loads']}, restored hour total "
            f"{info['restored_hour_kwh']} kWh, gap {info['gap_s']} s, read {info['load_ms']} ms",
            details,
        )

    def _q7(self) -> tuple[str, dict[str, Any]]:
        details = {
            "triggers": dict(self.triggers),
            "step_calc_ms": self.step_calc.as_dict(1000),
            "step_with_entity_writes_ms": self.step_total.as_dict(1000),
            "event_loop_lag_ms": self.loop_lag.as_dict(1000),
            "timer_drift_ms": self.timer_drift.as_dict(1000),
        }
        return (
            f"{sum(self.triggers.values())} steps {dict(self.triggers)}; step "
            f"{self.step_total.short(1000, 'ms')}; loop lag {self.loop_lag.short(1000, 'ms')}; "
            f"timer drift {self.timer_drift.short(1000, 'ms')}",
            details,
        )

    def _q8(self) -> tuple[str, dict[str, Any]]:
        card = self.global_info.get("card", {})
        details = {
            **card,
            "card_loads": self.saved.get("card_loads", 0),
            "card_last": self.saved.get("card_last"),
        }
        return (
            f"static path {card.get('static_path')}; mode {card.get('mode')}; "
            f"registration {card.get('registration')}; rendered in browser "
            f"{details['card_loads']} times. Check the card picker by hand",
            details,
        )

    def _circuit(self) -> tuple[str, dict[str, Any]]:
        details = {
            "chargers": [c.label for c in self.chargers.values()],
            "circuit_ids": self.circuit_ids(),
            "circuit_rating": self.circuit_rating(),
            **self.analysis.as_dict(),
            "split_test": self.split.details(),
        }
        if len(self.chargers) < 2:
            text = f"{len(self.chargers)} charger watched; add the second as a charger subentry"
        else:
            text = self.analysis.answer()
        if split := self.split.short():
            text = f"{split}; {text}"
        return text, details

    def _freshness(self) -> tuple[str, dict[str, Any]]:
        now = dt_util.utcnow().timestamp()
        chargers = [f for f in self.freshness.values() if f.charger is not None]
        details: dict[str, Any] = {
            "entities": {f.entity_id: f.as_dict(now) for f in chargers},
            "longest_gap_while_charging_s": {},
            "method": (
                "an update is a state_changed (value or attributes) or a state_reported (same "
                "value written again, State.last_reported); split by the charger's status at "
                "the update; unavailable is not an update; restarts start new gaps"
            ),
        }
        parts = []
        for charger in self.chargers.values():
            words = []
            for f in chargers:
                if f.charger != charger.label:
                    continue
                gaps = f.gaps["charging"]
                longest = gaps.max if gaps.count else 0.0
                if self.charging(charger) and (open_gap := f.open_gap(now)):
                    longest = max(longest, open_gap)
                details["longest_gap_while_charging_s"][f.entity_id] = round(longest, 1)
                if f.role in ("power", "session_energy"):
                    if not gaps.count:
                        words.append(f"{f.role} no updates")
                        continue
                    writes = f.reports["charging"]
                    words.append(
                        f"{f.role} {gaps.short()} longest {longest:.0f} s, "
                        f"{writes} same-value writes"
                    )
            if words:
                parts.append(f"{charger.label} while charging: {'; '.join(words)}")
        if not parts:
            return "No charger power entity watched", details
        return " | ".join(parts), details

    def _session(self) -> tuple[str, dict[str, Any]]:
        details = {
            "per_charger": self.sessions.session_details(),
            "session_energy_update_interval_s": {
                f.entity_id: {b: g.as_dict() for b, g in f.gaps.items()}
                for f in self.freshness.values()
                if f.role == "session_energy"
            },
            "method": (
                "a session runs from the status leaving disconnected to its return; energy and "
                "power are counted from the first drop (reset) of session energy if there is "
                "one, else from plug-in; power is integrated over the timeline"
            ),
        }
        return self.sessions.session_answer(), details

    def _plugin_limits(self) -> tuple[str, dict[str, Any]]:
        windows = probe_send_windows(self)
        return self.plugins.answer(windows), self.plugins.details(windows)

    def _foreign_limits(self) -> tuple[str, dict[str, Any]]:
        calls, tests = probe_calls(self), probe_send_windows(self)
        return self.foreign.answer(calls, tests), self.foreign.details(calls, tests)

    def _soc(self) -> tuple[str, dict[str, Any]]:
        now = dt_util.utcnow().timestamp()
        flaps = self.timeline.flapping()["per_entity"]
        details: dict[str, Any] = {}
        parts = []
        for entity_id in self.soc_entities:
            f = self.freshness.get(entity_id)
            if f is None:
                continue
            sid = self.timeline.ids.get(entity_id, "")
            details[entity_id] = {
                **f.as_dict(now),
                "unavailable": flaps.get(sid),
                "updates_while_charging": f.changes["charging"] + f.reports["charging"],
                "changes_while_charging": f.changes["charging"],
            }
            writes = sum(f.reports.values())
            changes = sum(f.changes.values())
            unchanged_h = f.longest_reports_only_s / 3600
            if writes:
                verdict = (
                    f"use last_reported: unchanged for up to {unchanged_h:.1f} h while "
                    "still being written"
                )
            else:
                verdict = "no same-value writes seen, so last_reported equals last_changed"
            charging_text = (
                f"{f.changes['charging']} changes while charging"
                if f.changes["charging"] or f.reports["charging"]
                else "no update while charging"
            )
            parts.append(
                f"{entity_id}: {changes} changes, {writes} same-value writes, {charging_text}; "
                f"{verdict}"
            )
        if not self.soc_entities:
            return "No car SoC sensor picked (options)", details
        return "; ".join(parts), details

    def report(self) -> str:
        """Return a markdown report of all answers."""
        lines = [f"Headroom probe report {dt_util.now().isoformat(timespec='seconds')}", ""]
        previous = self.saved.get("previous_run", {})
        for key, item in self.summaries().items():
            lines.append(f"**{key.upper()}** {item['question']}")
            lines.append(f"> {item['answer']}")
            if previous.get(key) and previous[key] != item["answer"]:
                lines.append(f"> Before the last reload or restart: {previous[key]}")
            lines.append("")
        return "\n".join(lines)
