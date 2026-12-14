"""Runtime of the Headroom probe: meter, Easee, control-like step, storage and summaries.

Everything the probe learns ends up in summaries(), which feeds the eight diagnostic
sensors (one per question), the "Log probe report" button and the diagnostics download.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections import Counter, deque
from collections.abc import Callable, Iterable
from datetime import datetime, timedelta
from typing import Any

from homeassistant.config_entries import ConfigEntry, ConfigSubentry
from homeassistant.const import STATE_UNAVAILABLE, STATE_UNKNOWN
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

from .const import (
    CONF_BUDGET,
    CONF_CHARGER,
    CONF_HOUR,
    CONF_POWER,
    CONF_TTL,
    DEFAULT_BUDGET,
    DIAG_EVERY_S,
    DOMAIN,
    ENERGY_UNITS,
    EVENT_CARD_LOADED,
    POWER_UNITS,
    READBACK_WINDOW_S,
    STEP_INTERVAL,
    STORAGE_VERSION,
)
from .easee import (
    ALLOWED_SERVICES,
    EASEE_DOMAIN,
    FORBIDDEN_SERVICES,
    SERVICE_DYNAMIC_LIMIT,
    TARGET_STYLES,
    ForbiddenEaseeCallError,
    async_call_easee,
    build_call,
    charger_id_of,
    describe_device_entities,
)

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
}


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

        # Easee (Q1, Q2).
        self.charger_id: str | None = None
        self.device_info: dict[str, Any] = {}
        self.roles: dict[str, str] = {}
        self.easee_entities: list[dict[str, Any]] = []
        self.easee_intervals: dict[str, Interval] = {}
        self.easee_services: dict[str, bool] = {}
        self.limit_fields: list[str] = []
        self.target_style: str | None = None
        # Kept in hass.data so that Q1 and Q2 survive a reload (not a restart).
        self.calls: deque[dict[str, Any]] = domain_data.setdefault("calls", deque(maxlen=20))
        self.pending: dict[str, Any] | None = None
        self.readbacks: deque[dict[str, Any]] = domain_data.setdefault(
            "readbacks", deque(maxlen=10)
        )
        self.last_set: float | None = None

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
        """Restore state, discover the charger and start listening."""
        await self._async_restore()
        await self._async_setup_easee()
        hass = self.hass
        for entity_id in self.meter_entities:
            self._read_meter(entity_id, hass.states.get(entity_id))
        self._unsubs += [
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
        """Stop listening and write the store now (Q6)."""
        for unsub in self._unsubs:
            unsub()
        self._unsubs.clear()
        if self._lag_handle:
            self._lag_handle.cancel()
        self._advance(dt_util.utcnow())
        self._close_readback()
        self.saved["previous_run"] = {k: v["answer"] for k, v in self.summaries().items()}
        await self.store.async_save(self._data())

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
        if self.pending and time.monotonic() - self.pending["t0"] > READBACK_WINDOW_S:
            self._close_readback()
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
        fields = descriptions.get(EASEE_DOMAIN, {}).get(SERVICE_DYNAMIC_LIMIT, {}).get("fields", {})
        self.limit_fields = sorted(fields)
        if not self.charger_device_id:
            return
        device = dr.async_get(hass).async_get(self.charger_device_id)
        self.charger_id = charger_id_of(device)
        if device:
            self.device_info = {
                "name": device.name_by_user or device.name,
                "manufacturer": device.manufacturer,
                "model": device.model,
                "identifiers": sorted(list(i) for i in device.identifiers),
                "via_device_id": device.via_device_id,
            }
        self.roles, self.easee_entities = describe_device_entities(hass, self.charger_device_id)
        _LOGGER.info(
            "Q1 easee services %s, set_charger_dynamic_limit fields %s, device %s, charger_id %s",
            self.easee_services,
            self.limit_fields,
            self.device_info,
            self.charger_id,
        )
        _LOGGER.info("Q2 role guesses %s", self.roles)
        for info in self.easee_entities:
            _LOGGER.info("Q2 easee entity %s", info)
        ids = [e["entity_id"] for e in self.easee_entities]
        if ids:
            self._unsubs.append(async_track_state_change_event(hass, ids, self._on_easee_change))
        self._capture_initial_limit()

    def _role_state(self, role: str) -> State | None:
        entity_id = self.roles.get(role)
        return self.hass.states.get(entity_id) if entity_id else None

    def reported_limit(self) -> float | None:
        """Return the dynamic limit the charger reports, if an entity was found."""
        state = self._role_state("dynamic_limit")
        return _num(state.state) if state else None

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
    def _on_easee_change(self, event: Event[EventStateChangedData]) -> None:
        entity_id, new = event.data["entity_id"], event.data["new_state"]
        now = time.monotonic()
        self.easee_intervals.setdefault(entity_id, Interval()).tick(now)
        if entity_id == self.roles.get("dynamic_limit"):
            self._capture_initial_limit()
        pending = self.pending
        if pending is None or new is None:
            return
        delay = round(now - pending["t0"], 2)
        pending["first_change"].setdefault(entity_id, {"delay_s": delay, "state": new.state})
        value = _num(new.state)
        if (
            pending.get("readback_s") is None
            and entity_id == self.roles.get("dynamic_limit")
            and value is not None
            and abs(value - pending["value"]) < 0.05
        ):
            pending["readback_s"] = delay
            _LOGGER.info("Q2 read-back: %s showed %s A after %.2f s", entity_id, value, delay)
            self.step("readback")

    @callback
    def _close_readback(self) -> None:
        if self.pending:
            self.readbacks.append(self.pending)
            _LOGGER.info("Q2 read-back window closed: %s", self.pending)
            self.pending = None

    async def async_set_limit(
        self, current: float, styles: Iterable[str] | None = None, *, test_all: bool = False
    ) -> list[dict[str, Any]]:
        """Send easee.set_charger_dynamic_limit, trying each way of naming the charger."""
        if not self.charger_device_id:
            raise HomeAssistantError("No Easee charger was picked in setup")
        self._capture_initial_limit()
        if styles is None:
            styles = [self.target_style] if self.target_style else list(TARGET_STYLES)
        results: list[dict[str, Any]] = []
        chosen: str | None = None
        for style in styles:
            rec: dict[str, Any] = {"at": dt_util.utcnow().isoformat(), "style": style}
            mono = time.monotonic()
            try:
                data, target = build_call(style, self.charger_device_id, self.charger_id)
                data["current"] = current
                if self.ttl:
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
                self._close_readback()
                self.pending = {"value": current, "style": style, "t0": mono, "first_change": {}}
            self.calls.append(rec)
            results.append(rec)
            if chosen and not test_all:
                break
        if chosen is None:
            raise HomeAssistantError(f"Every way of naming the charger failed: {results}")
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
        """Return question, short answer and details for each of the eight questions."""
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
            "device": self.device_info,
            "easee_services_present": self.easee_services,
            "set_charger_dynamic_limit_fields": self.limit_fields,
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
        intervals = {e: i.stats.as_dict() for e, i in self.easee_intervals.items()}
        readbacks = [*self.readbacks, *([self.pending] if self.pending else [])]
        clean = [{k: v for k, v in r.items() if k != "t0"} for r in readbacks]
        details = {
            "roles": self.roles,
            "update_interval_s": intervals,
            "readbacks": clean,
            "entities": self.easee_entities,
        }
        if not self.roles:
            return "No Easee entities found (check charger device and disabled entities)", details
        parts = []
        for role, entity_id in self.roles.items():
            stats = self.easee_intervals.get(entity_id)
            parts.append(f"{role}={entity_id} ({stats.stats.short() if stats else 'no updates'})")
        delays = [r["readback_s"] for r in readbacks if r.get("readback_s") is not None]
        if delays:
            parts.append(f"limit read-back {min(delays):.1f}-{max(delays):.1f} s")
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
