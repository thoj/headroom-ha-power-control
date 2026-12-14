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
from collections.abc import Callable
from dataclasses import replace
from datetime import datetime, timedelta
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import Event, EventStateChangedData, HomeAssistant, callback
from homeassistant.helpers.event import async_track_state_change_event, async_track_time_interval
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from . import readers
from .actions import Sender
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
        self.chargers = {
            i.id: readers.charger_entities(hass, i.data)
            for i in self.items
            if i.type == SUBENTRY_CHARGER
        }
        self.circuits: dict[str, tuple[str, float]] = {}  # charger id -> circuit id, rating
        self.base_config = control_config(self.settings, self.items)  # ValueError: bad setup
        self.config = self.base_config
        self.state = ControlState()
        self.status: Status | None = None
        self.assumed: dict[str, tuple[float, datetime]] = {}  # S4: car id -> value, when set
        self.setup_sent: list[str] = []
        self.store: Store[dict[str, Any]] = Store(hass, STORE_VERSION, store_key(entry.entry_id))
        self.sender = Sender(
            hass,
            serials=lambda cid: self.chargers[cid].serial if cid in self.chargers else None,
            items={
                i.id: i.data for i in self.items if i.type in (SUBENTRY_LOAD, SUBENTRY_THERMOSTAT)
            },
            notify_target=self.settings.get(CONF_NOTIFY),
        )
        self._lock = asyncio.Lock()
        self._listeners: list[Callable[[], None]] = []
        self._unsubs: list[Callable[[], None]] = []
        self._last_step = 0.0
        self._config_error: str | None = None

    # ------------------------------------------------------------ lifecycle

    async def async_start(self) -> None:
        """Load the stored state, send the setup commands, start the triggers, step once."""
        if data := await self.store.async_load():
            self._restore(data)
        self._learn_circuits()
        await self._send_setup()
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

    def _data(self) -> dict[str, Any]:
        return {
            "state": self.state.to_dict(),
            "assumed": {car: [pct, at.isoformat()] for car, (pct, at) in self.assumed.items()},
            "setup_sent": self.setup_sent,
        }

    # ------------------------------------------------------------ circuits

    def _learn_circuits(self) -> bool:
        """Read each charger's circuit from its status entity. True when it changed."""
        found = {
            cid: circuit
            for cid, entities in self.chargers.items()
            if (circuit := readers.charger_circuit(self.hass, entities)) is not None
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
            if str(error) != self._config_error:
                self._config_error = str(error)
                _LOGGER.error("Headroom ignores the Easee circuits: %s", error)
            return base
        self._config_error = None
        return config

    async def _send_setup(self) -> None:
        """C7, U7: phase modes and offline limits, sent once and again only when changed."""
        commands = setup_commands(self.config)
        new = [c for c in commands if _signature(c) not in self.setup_sent]
        if not new:
            return
        await self.sender.send(new, self.dry_run)
        if not self.dry_run:  # What is sent now, and nothing older, counts as sent.
            self.setup_sent = sorted(_signature(c) for c in commands)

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
            chargers={cid: readers.read_charger(self.hass, e) for cid, e in self.chargers.items()},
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

    async def async_step(self) -> None:
        """Run one control step and send what it decides."""
        async with self._lock:
            self._last_step = monotonic.monotonic()
            if self._learn_circuits():
                await self._send_setup()
            try:
                result = step(self.config, self.state, self.read(dt_util.now()))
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
