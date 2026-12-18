"""The control loop inside Home Assistant: read, step, send, store (N2, N3, N8).

A step runs every 10 seconds and whenever the meter's power changes, so a reduction goes out
within seconds of the meter value that showed it (K3, N2). Steps never overlap. The core's
state is stored after each step (written at most every 10 seconds, and on shutdown), so hour
totals, month peaks, shed loads, thermostat targets and overrides survive a restart (N3).
Control resumes at once when the entry loads.
"""

from __future__ import annotations

import asyncio
import logging
import time as monotonic
from collections.abc import Callable, Iterable
from dataclasses import replace
from datetime import datetime, timedelta
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import Event, EventStateChangedData, HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.event import async_track_state_change_event, async_track_time_interval
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from . import readers
from .actions import Sender
from .chargers.base import BoundCharger
from .chargers.registry import bind_charger
from .config import Item, control_config
from .const import (
    CONF_DRY_RUN,
    CONF_NOTIFY,
    CONF_POWER,
    DOMAIN,
    SUBENTRY_CAR,
    SUBENTRY_CHARGER,
    SUBENTRY_LOAD,
    SUBENTRY_THERMOSTAT,
)
from .core import (
    CircuitConfig,
    ControlConfig,
    ControlState,
    Readings,
    Status,
    as_obeyed,
    set_charge_now,
    set_enabled,
    set_excluded,
    setup_commands,
    step,
)

_LOGGER = logging.getLogger(__package__)

STORE_VERSION = 1
STEP_INTERVAL = timedelta(seconds=10)
SAVE_DELAY_S = 10
MIN_GAP_S = 1.0  # A meter change right after a step waits for the next one.


def store_key(entry_id: str) -> str:
    return f"{DOMAIN}.{entry_id}"


class HeadroomRuntime:
    """One Headroom entry while it is loaded."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        self.hass = hass
        self.entry = entry
        self.settings: dict[str, Any] = {**entry.data, **entry.options}
        self.items = [
            Item(sid, s.subentry_type, s.title, dict(s.data)) for sid, s in entry.subentries.items()
        ]
        self.dry_run = bool(self.settings.get(CONF_DRY_RUN, False))
        self.chargers: dict[str, BoundCharger] = {
            i.id: bind_charger(hass, i.data) for i in self.items if i.type == SUBENTRY_CHARGER
        }
        self.home_device_id = ""  # Set when the entities are added.
        self.circuits: dict[str, tuple[str, float]] = {}  # charger id -> circuit id, rating
        # E4: values set through the setting entities, by item id ("" for the home): key ->
        # [value, the setup's value when it was set]. A later change in the setup wins.
        self.overrides: dict[str, dict[str, list[Any]]] = {}
        self.base_config = control_config(self.settings, self.items)  # ValueError: bad setup
        self.config = self.base_config
        self.state = ControlState()
        self.status: Status | None = None
        self.assumed: dict[str, tuple[float, datetime]] = {}  # S4: car id -> value, when set
        self.setup_sent: list[str] = []
        # N8: in dry run, what setup would have sent, so it is logged once and not at every
        # reload. Kept apart from setup_sent, so turning dry run off sends it for real.
        self.dry_setup: list[str] = []
        self.store: Store[dict[str, Any]] = Store(hass, STORE_VERSION, store_key(entry.entry_id))
        self.sender = Sender(
            hass,
            chargers={cid: charger.actions for cid, charger in self.chargers.items()},
            items={
                i.id: i.data for i in self.items if i.type in (SUBENTRY_LOAD, SUBENTRY_THERMOSTAT)
            },
            notify_target=self.settings.get(CONF_NOTIFY),
        )
        self._lock = asyncio.Lock()
        self._listeners: list[Callable[[], None]] = []
        self._unsubs: list[Callable[[], None]] = []
        self._last_step = 0.0
        self._started_at = dt_util.utcnow()
        self.config_error: str | None = None

    # ------------------------------------------------------------ lifecycle

    async def async_start(self) -> None:
        """Load the stored state, send the setup commands, start the triggers, step once."""
        if data := await self.store.async_load():
            self._restore(data)
        self._learn_circuits()
        await self._send_setup()
        self._started_at = dt_util.utcnow()
        self._unsubs.append(
            async_track_time_interval(self.hass, self._on_timer, STEP_INTERVAL, name="Headroom")
        )
        self._unsubs.append(
            async_track_state_change_event(
                self.hass, [str(self.settings[CONF_POWER])], self._on_meter
            )
        )
        await self.async_step()

    async def async_stop(self) -> None:
        """Stop the triggers and write the state now."""
        while self._unsubs:
            self._unsubs.pop()()
        async with self._lock:
            await self.store.async_save(self._data())

    def _restore(self, data: dict[str, Any]) -> None:
        try:
            self.state = ControlState.from_dict(data["state"])
        except (KeyError, TypeError, ValueError):
            _LOGGER.exception("The stored Headroom state could not be read; starting afresh")
            return
        self.assumed = {
            car: (float(pct), datetime.fromisoformat(at))
            for car, (pct, at) in data.get("assumed", {}).items()
        }
        self.setup_sent = list(data.get("setup_sent", []))
        self.dry_setup = list(data.get("dry_setup", []))
        self.overrides = dict(data.get("overrides", {}))
        try:
            self.base_config = self._build(self.overrides)
        except ValueError as error:
            _LOGGER.warning("Headroom drops the stored setting changes: %s", error)
            self.overrides = {}
        self.config = self.base_config

    def _data(self) -> dict[str, Any]:
        return {
            "state": self.state.to_dict(),
            "assumed": {car: [pct, at.isoformat()] for car, (pct, at) in self.assumed.items()},
            "setup_sent": self.setup_sent,
            "dry_setup": self.dry_setup,
            "overrides": self.overrides,
        }

    # ------------------------------------------------------------ settings (E4)

    def _source(self, item_id: str) -> dict[str, Any]:
        if not item_id:
            return self.settings
        return next(dict(i.data) for i in self.items if i.id == item_id)

    def _build(self, overrides: dict[str, dict[str, list[Any]]]) -> ControlConfig:
        def laid(item_id: str, data: dict[str, Any]) -> dict[str, Any]:
            changed = overrides.get(item_id, {})
            return data | {k: v for k, (v, base) in changed.items() if data.get(k) == base}

        items = [replace(i, data=laid(i.id, dict(i.data))) for i in self.items]
        return control_config(laid("", self.settings), items)

    def value(self, key: str, item_id: str = "") -> Any:
        """The setting in use: set through its entity, or else from the setup."""
        source = self._source(item_id)
        changed = self.overrides.get(item_id, {}).get(key)
        if changed is not None and source.get(key) == changed[1]:
            return changed[0]
        return source.get(key)

    async def async_set_value(self, key: str, value: Any, item_id: str = "") -> None:
        """Change one setting from its entity. Refused with the core's words if it does not fit."""
        async with self._lock:
            overrides = {k: dict(v) for k, v in self.overrides.items()}
            overrides.setdefault(item_id, {})[key] = [value, self._source(item_id).get(key)]
            try:
                self.base_config = self._build(overrides)
            except ValueError as error:
                raise HomeAssistantError(str(error)) from error
            self.overrides = overrides
            self.config = self._with_circuits()
            self.store.async_delay_save(self._data, SAVE_DELAY_S)
        await self.async_step()

    async def async_forget_values(self, key: str, item_ids: Iterable[str]) -> None:
        """Drop the changes to ``key`` made through these items' entities (E4): a form in
        Configure has just set it for them (E5)."""
        ids = set(item_ids)
        async with self._lock:
            self.overrides = {
                item_id: {k: v for k, v in changed.items() if not (item_id in ids and k == key)}
                for item_id, changed in self.overrides.items()
            }
            self.base_config = self._build(self.overrides)
            self.config = self._with_circuits()
            self.store.async_delay_save(self._data, SAVE_DELAY_S)
        await self.async_step()

    def car_device_id(self, charger_id: str) -> str | None:
        """The device of the charger's linked car, so the card can show the car's figures."""
        car_id = next((c.car_id for c in self.config.chargers if c.id == charger_id), None)
        if car_id is None:
            return None
        device = dr.async_get(self.hass).async_get_device_by_identifier(
            (DOMAIN, car_id), self.entry.entry_id
        )
        return None if device is None else device.id

    def limit_changes(self, charger_id: str, kept: int = 5) -> list[dict[str, Any]]:
        """O12: the latest limit changes another service made, newest first, for the card."""
        charger = self.state.chargers.get(charger_id)
        if charger is None:
            return []
        return [c.to_dict() for c in reversed(charger.limit_changes[-kept:])]

    @property
    def status_word(self) -> str:
        """D4: off, dry run, safe mode, over budget, shedding, limiting or normal."""
        status = self.status
        if status is None or not status.enabled:
            return "off"
        if self.dry_run:
            return "dry_run"
        if status.safe_mode:
            return "safe_mode"
        shed = any(
            v.state == "shed" for v in (*status.loads.values(), *status.thermostats.values())
        )
        limited = any(v.state in ("limited", "paused") for v in status.chargers.values())
        nothing_left = self.state.nothing_left_window == status.window_start
        if nothing_left and status.headroom_kwh < 0:  # Everything is down, still over.
            return "over_budget"
        if shed:
            return "shedding"
        return "limiting" if limited else "normal"

    # ------------------------------------------------------------ circuits

    def _learn_circuits(self) -> bool:
        """Read each charger's circuit, for a type that has one. True when it changed."""
        found = {
            cid: circuit
            for cid, charger in self.chargers.items()
            if (circuit := charger.circuit(self.hass)) is not None
        }
        if found == self.circuits:
            return False
        self.circuits = found
        self.config = self._with_circuits()
        return True

    def _with_circuits(self) -> ControlConfig:
        base = self.base_config
        if not self.circuits:
            return base
        ratings: dict[str, float] = {}
        for circuit_id, rating in self.circuits.values():
            ratings[circuit_id] = rating
        chargers = tuple(
            replace(c, circuit_id=self.circuits[c.id][0]) if c.id in self.circuits else c
            for c in base.chargers
        )
        try:
            config = replace(
                base,
                chargers=chargers,
                circuits=tuple(CircuitConfig(cid, rating) for cid, rating in ratings.items()),
            )
        except ValueError as error:
            if str(error) != self.config_error:
                self.config_error = str(error)
                _LOGGER.error("Headroom ignores the chargers' circuits: %s", error)
            return base
        self.config_error = None
        return config

    async def _send_setup(self) -> None:
        """C7, U7: phase modes and offline limits, sent once and again only when changed."""
        commands = setup_commands(self.config)
        done = self.dry_setup if self.dry_run else self.setup_sent
        new = [c for c in commands if _signature(c) not in done]
        if not new:
            return
        await self.sender.send(new, self.dry_run)
        signatures = sorted(_signature(c) for c in commands)  # What is sent now, nothing older.
        if self.dry_run:
            self.dry_setup = signatures
        else:
            self.setup_sent = signatures

    # ------------------------------------------------------------ steps

    @callback
    def _on_timer(self, _now: datetime) -> None:
        self._schedule()

    @callback
    def _on_meter(self, _event: Event[EventStateChangedData]) -> None:
        if monotonic.monotonic() - self._last_step >= MIN_GAP_S:
            self._schedule()

    @callback
    def _schedule(self) -> None:
        self.entry.async_create_background_task(self.hass, self.async_step(), "Headroom step")

    def read(self, now: datetime) -> Readings:
        """Everything one step reads (R4)."""
        items = {i.id: i for i in self.items}
        return Readings(
            now=now,
            meter=readers.read_meter(self.hass, self.settings),
            chargers={cid: charger.read(self.hass) for cid, charger in self.chargers.items()},
            cars={
                i.id: readers.read_car(self.hass, i.data, self.assumed.get(i.id))
                for i in items.values()
                if i.type == SUBENTRY_CAR
            },
            loads={
                i.id: readers.read_load(self.hass, i.data)
                for i in items.values()
                if i.type == SUBENTRY_LOAD
            },
            thermostats={
                i.id: readers.read_thermostat(self.hass, i.data)
                for i in items.values()
                if i.type == SUBENTRY_THERMOSTAT
            },
        )

    def _waiting_for_meter(self, readings: Readings) -> bool:
        """K6: after a start, the meter's first reading is waited for up to the meter timeout.

        The last reading is not kept over a restart, so a meter reader that is not back yet
        would otherwise start safe mode at the first step: on the real home, 2026-12-17, a
        restart dropped Venstre from 14 A to 6 A for a minute. Until the reading comes or the
        timeout passes, nothing is decided and the chargers keep the limits they have.
        """
        if readings.meter is not None or self.state.last_meter is not None:
            return False
        return readings.now - self._started_at <= self.config.meter_timeout

    async def async_step(self) -> None:
        """Run one control step and send what it decides."""
        async with self._lock:
            if self._learn_circuits():
                await self._send_setup()
            try:
                readings = self.read(dt_util.now())
                if self._waiting_for_meter(readings):
                    return  # Not a step: the meter's first reading then steps at once.
                self._last_step = monotonic.monotonic()
                if self.dry_run:  # N8: the chargers as they would be, had they obeyed.
                    readings = as_obeyed(self.state, readings)
                result = step(self.config, self.state, readings)
            except Exception:
                _LOGGER.exception("Headroom's control step failed; nothing was sent")
                return
            self.state, self.status = result.state, result.status
            await self.sender.send(result.commands, self.dry_run)
            self.store.async_delay_save(self._data, SAVE_DELAY_S)
        for listener in list(self._listeners):
            listener()

    # ------------------------------------------------------------ for entities

    @callback
    def async_add_listener(self, listener: Callable[[], None]) -> Callable[[], None]:
        """Call ``listener`` after every step. Returns the function that removes it."""
        self._listeners.append(listener)
        return lambda: self._listeners.remove(listener)

    async def async_set_enabled(self, on: bool) -> None:
        """K8: the master switch."""
        async with self._lock:
            self.state = set_enabled(self.config, self.state, on)
        await self.async_step()

    async def async_set_charge_now(self, charger_id: str, on: bool) -> None:
        """C18: charge now."""
        async with self._lock:
            self.state = set_charge_now(self.config, self.state, charger_id, on)
        await self.async_step()

    async def async_set_excluded(self, charger_id: str, on: bool) -> None:
        """C18: leave the charger alone."""
        async with self._lock:
            self.state = set_excluded(self.config, self.state, charger_id, on)
        await self.async_step()

    async def async_set_assumed_soc(self, car_id: str, pct: float) -> None:
        """S4: the user or an automation sets the assumed state of charge."""
        async with self._lock:
            self.assumed[car_id] = (pct, dt_util.now())
        await self.async_step()


def _signature(command: Any) -> str:
    detail = getattr(command, "phase_mode", None) or getattr(command, "currents_a", None)
    return f"{type(command).__name__}:{command.charger_id}:{detail}"
