"""Stand-in for the Easee integration, for level 4 only (docs/Testing.md).

It takes the domain ``easee`` so Headroom finds it as it finds the real one: a device with
the Easee serial as identifier, the entities easee_hass gives (same keys and unique ids),
the status attributes that name the circuit, and the same actions. Behind them runs the
simulator's charger, circuit and car (simulator/easee.py, copied in as ``sim``), which
carry what the step 0 probes showed: a pause is 0 A, a resume 32 A, limits apply after a
few seconds, and the circuit falls back to its offline limit when its time to live runs out.

For the tests it also records every call (the Calls sensor), lets a car be plugged in and
unplugged, and counts a minute of time to live as ``ttl_minute_s`` seconds (N9).
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

import voluptuous as vol
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant, ServiceCall, SupportsResponse, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from custom_components.headroom.chargers.calls import ServiceCall as EaseeCall

from .sim.car import SimCar
from .sim.circuit import SimCircuit
from .sim.easee import KNOWN_SERVICES, ForbiddenActionError, SimEaseeCharger

_LOGGER = logging.getLogger(__name__)

DOMAIN = "easee"
PLATFORMS = [Platform.BINARY_SENSOR, Platform.SENSOR]
TICK = timedelta(seconds=1)
CALLS_KEPT = 500
FORBIDDEN = ("set_charger_max_limit", "set_circuit_max_limit")


@dataclass
class StandIn:
    """One charger on its own circuit, and its record."""

    serial: str
    name: str
    circuit_id: str
    charger: SimEaseeCharger
    circuit: SimCircuit
    calls: list[dict[str, Any]] = field(default_factory=list)
    listeners: list[Any] = field(default_factory=list)
    store: Store[dict[str, Any]] | None = None

    # A real charger keeps its limits and its car through a Home Assistant restart.
    def data(self) -> dict[str, Any]:
        charger, circuit, car = self.charger, self.circuit, self.charger.car
        return {
            "dynamic_limit_a": charger.dynamic_limit_a,
            "paused": charger.paused,
            "phase_mode": charger.phase_mode,
            "session_energy_kwh": charger.session_energy_kwh,
            "car": None
            if car is None
            else {
                "capacity_kwh": car.capacity_kwh,
                "soc_pct": car.soc_pct,
                "target_pct": car.target_pct,
                "max_current_a": car.max_current_a,
                "phases": car.phases,
            },
            "circuit_dynamic_a": circuit.dynamic_a,
            "circuit_expires_at": circuit.expires_at.isoformat() if circuit.expires_at else None,
            "circuit_offline_a": circuit.offline_a,
            "circuit_on_offline": circuit.on_offline,
            "calls": self.calls,
        }

    def restore(self, data: dict[str, Any]) -> None:
        charger, circuit = self.charger, self.circuit
        charger.dynamic_limit_a = data["dynamic_limit_a"]
        charger.paused = data["paused"]
        charger.phase_mode = data["phase_mode"]
        charger.session_energy_kwh = data["session_energy_kwh"]
        if data["car"]:
            charger.car = SimCar(**data["car"])
        circuit.dynamic_a = tuple(data["circuit_dynamic_a"]) if data["circuit_dynamic_a"] else None  # type: ignore[assignment]
        expires = data["circuit_expires_at"]
        circuit.expires_at = datetime.fromisoformat(expires) if expires else None
        circuit.offline_a = tuple(data["circuit_offline_a"]) if data["circuit_offline_a"] else None  # type: ignore[assignment]
        circuit.on_offline = data["circuit_on_offline"]
        circuit._changed()
        self.calls = list(data["calls"])

    def save(self) -> None:
        if self.store is not None:
            self.store.async_delay_save(self.data, 2)  # And at shutdown (final write).

    def record(self, service: str, data: dict[str, Any], result: str) -> None:
        self.calls.append(
            {"at": dt_util.utcnow().isoformat(), "service": service, "data": data, "result": result}
        )
        del self.calls[:-CALLS_KEPT]
        self.save()

    def tick(self, now: datetime, seconds: float) -> None:
        charger, circuit = self.charger, self.circuit
        charger.apply_due(now)
        circuit.update(now)
        charger.update(now)
        p1, p2, p3 = circuit.limits()
        available = min(p1, p2, p3) if charger.phases_in_use == 3 else p1
        charger.circuit_cap_a = int(available) if charger.desired_a() > available else None
        if charger.car is not None:
            kwh = charger.power_w() * seconds / 3_600_000
            charger.session_energy_kwh += kwh
            charger.car.add_energy(kwh, now)
        for listener in self.listeners:
            listener()
        self.save()


def _stand_ins(hass: HomeAssistant) -> dict[str, StandIn]:
    stand_ins: dict[str, StandIn] = hass.data.setdefault(DOMAIN, {})
    return stand_ins


def _find(hass: HomeAssistant, data: dict[str, Any]) -> StandIn:
    stand_ins = _stand_ins(hass)
    if (serial := data.get("charger_id")) and serial in stand_ins:
        return stand_ins[serial]
    if circuit := data.get("circuit_id"):
        for item in stand_ins.values():
            if item.circuit_id == str(circuit):
                return item
    if device_id := data.get("device_id"):
        device = dr.async_get(hass).async_get(device_id)
        for domain, ident in device.identifiers if device else ():
            if domain == DOMAIN and ident in stand_ins:
                return stand_ins[ident]
    raise HomeAssistantError(f"no Easee charger for {data}")


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    data = entry.data
    ttl_minute = timedelta(seconds=float(data.get("ttl_minute_s", 60)))
    circuit = SimCircuit(
        str(data["circuit_id"]), float(data["circuit_rating"]), ttl_minute=ttl_minute
    )
    charger = SimEaseeCharger(
        id=data["serial"],
        phases=int(data.get("phases", 3)),
        hardware_max_a=32,
        apply_delay=timedelta(seconds=float(data.get("apply_delay_s", 1.2))),
        dynamic_limit_a=int(data.get("initial_limit_a", 20)),
        circuit=circuit,
    )
    circuit.chargers.append(charger.id)
    item = StandIn(data["serial"], data["name"], str(data["circuit_id"]), charger, circuit)
    item.store = Store(hass, 1, f"easee_standin.{item.serial}")
    if stored := await item.store.async_load():
        item.restore(stored)
    _stand_ins(hass)[item.serial] = item
    dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, item.serial)},
        name=item.name,
        manufacturer="Easee",
        model="Home (stand-in)",
    )
    last = [dt_util.utcnow()]

    @callback
    def _tick(now: datetime) -> None:
        seconds = (now - last[0]).total_seconds()
        last[0] = now
        item.tick(now, seconds)

    entry.async_on_unload(async_track_time_interval(hass, _tick, TICK))
    entry.async_on_unload(lambda: _stand_ins(hass).pop(item.serial, None))
    _register_services(hass)
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)


def _register_services(hass: HomeAssistant) -> None:
    if hass.services.has_service(DOMAIN, "action_command"):
        return

    async def easee_action(call: ServiceCall) -> None:
        data = dict(call.data)
        item = _find(hass, data)
        try:
            item.charger.call_service(EaseeCall(DOMAIN, call.service, data), dt_util.utcnow())
        except (ForbiddenActionError, ValueError) as err:
            item.record(call.service, data, f"refused: {err}")
            raise HomeAssistantError(str(err)) from err
        item.record(call.service, data, "ok")

    target = {
        vol.Optional("charger_id"): cv.string,
        vol.Optional("circuit_id"): vol.Coerce(int),
        vol.Optional("device_id"): cv.string,
    }
    for service in sorted(KNOWN_SERVICES) + list(FORBIDDEN):
        hass.services.async_register(
            DOMAIN, service, easee_action, schema=vol.Schema(target, extra=vol.ALLOW_EXTRA)
        )

    async def plug_in(call: ServiceCall) -> None:
        item = _find(hass, dict(call.data))
        item.charger.plug_in(
            SimCar(
                capacity_kwh=float(call.data.get("capacity_kwh", 60)),
                soc_pct=float(call.data.get("soc_pct", 30)),
                target_pct=float(call.data.get("target_pct", 100)),
                max_current_a=int(call.data.get("max_current_a", 32)),
                phases=int(call.data.get("phases", 3)),
            )
        )

    async def unplug(call: ServiceCall) -> None:
        _find(hass, dict(call.data)).charger.unplug()

    async def calls(call: ServiceCall) -> dict[str, Any]:
        item = _find(hass, dict(call.data))
        return {"calls": list(item.calls)}

    hass.services.async_register(
        DOMAIN, "test_plug_in", plug_in, schema=vol.Schema(target, extra=vol.ALLOW_EXTRA)
    )
    hass.services.async_register(DOMAIN, "test_unplug", unplug, schema=vol.Schema(target))
    hass.services.async_register(
        DOMAIN,
        "test_calls",
        calls,
        schema=vol.Schema(target),
        supports_response=SupportsResponse.ONLY,
    )
