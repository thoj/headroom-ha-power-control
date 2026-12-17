"""Headroom's sensors: the hour, the month, each charger, car and thermostat (E, D3 to D7)."""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import (
    PERCENTAGE,
    UnitOfElectricCurrent,
    UnitOfEnergy,
    UnitOfPower,
    UnitOfTemperature,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .const import SUBENTRY_CAR, SUBENTRY_CHARGER, SUBENTRY_THERMOSTAT
from .entity import HeadroomEntity, add_per_item

if TYPE_CHECKING:
    from .runtime import HeadroomRuntime

STATUS_WORDS = ["off", "dry_run", "safe_mode", "over_budget", "shedding", "limiting", "normal"]
CHARGER_STATES = ["charging", "limited", "paused", "waiting", "done", "idle", "excluded", "off"]
DEADLINES = ["no_plan", "on_track", "at_risk", "will_miss"]
# Sensors earlier versions had. Their registry entries are removed so they do not linger.
# A timestamp sensor has no unit, so Activity lists every change to it: these became
# attributes of a sensor with a unit, which Activity leaves out.
REMOVED_SENSORS = (
    "hour_ends",  # The hour_ends attribute of energy_this_hour.
    "finish_time",  # The finish attribute of a car's energy_needed (S11).
)


def _key(text: str) -> str:
    return text.replace(" ", "_")


@dataclass(frozen=True, kw_only=True)
class HeadroomSensorDescription(SensorEntityDescription):
    """A sensor and how to read its value from the runtime."""

    value: Callable[[HeadroomRuntime, str], Any]
    attributes: Callable[[HeadroomRuntime, str], dict[str, Any]] | None = None


def _status(fn: Callable[[Any], Any]) -> Callable[[HeadroomRuntime, str], Any]:
    return lambda rt, _item: None if rt.status is None else fn(rt.status)


def _month(fn: Callable[[Any], Any]) -> Callable[[HeadroomRuntime, str], Any]:
    return lambda rt, _item: (
        None if rt.status is None or rt.status.month is None else fn(rt.status.month)
    )


def _peak(index: int) -> Callable[[HeadroomRuntime, str], Any]:
    def value(rt: HeadroomRuntime, _item: str) -> float | None:
        if rt.status is None or rt.status.month is None:
            return None
        peaks = rt.status.month.peaks_kwh
        return round(peaks[index], 3) if index < len(peaks) else None

    return value


def _view(kind: str, fn: Callable[[Any], Any]) -> Callable[[HeadroomRuntime, str], Any]:
    def value(rt: HeadroomRuntime, item: str) -> Any:
        if rt.status is None:
            return None
        view = getattr(rt.status, kind).get(item)
        return None if view is None else fn(view)

    return value


def _last_action(rt: HeadroomRuntime, _item: str) -> str | None:
    reason = rt.state.last_reason
    return None if reason is None else reason[:255]


def _log_attributes(rt: HeadroomRuntime, _item: str) -> dict[str, Any]:
    log = list(rt.sender.log)[-10:]
    return {"log": [e.to_dict() for e in reversed(log)]}


def _ready_by(rt: HeadroomRuntime, item: str) -> dict[str, Any]:
    view = None if rt.status is None else rt.status.cars.get(item)
    ready = None if view is None else view.ready_by
    return {"ready_by": None if ready is None else ready.isoformat()}


def _hour_ends(rt: HeadroomRuntime, _item: str) -> dict[str, Any]:
    # An attribute, not a timestamp sensor of its own: a sensor with no unit gets an Activity
    # entry for every change, which here would be one each hour.
    ends = None if rt.status is None else rt.status.window_end
    return {"hour_ends": None if ends is None else ends.isoformat()}


def _finish(rt: HeadroomRuntime, item: str) -> dict[str, Any]:
    # An attribute, not a timestamp sensor: the estimate moves whenever a charger's current
    # changes, and each change of a sensor with no unit is an entry in Activity.
    view = None if rt.status is None else rt.status.cars.get(item)
    finish = None if view is None else view.finish_at
    return {"finish": None if finish is None else finish.isoformat()}


def _kwh(**kw: Any) -> dict[str, Any]:
    return {
        "native_unit_of_measurement": UnitOfEnergy.KILO_WATT_HOUR,
        "device_class": SensorDeviceClass.ENERGY,
        "suggested_display_precision": 2,
    } | kw


HOME_SENSORS = (
    HeadroomSensorDescription(
        key="status",
        device_class=SensorDeviceClass.ENUM,
        options=STATUS_WORDS,
        value=lambda rt, _item: rt.status_word,
    ),
    HeadroomSensorDescription(
        key="energy_this_hour",
        **_kwh(state_class=SensorStateClass.TOTAL),
        value=_status(lambda s: round(s.energy_kwh, 3)),
        attributes=_hour_ends,
    ),
    HeadroomSensorDescription(
        key="projected_hour_use",
        **_kwh(),
        value=_status(lambda s: round(s.projected_kwh, 3)),
    ),
    HeadroomSensorDescription(
        key="effective_hour_budget",
        **_kwh(),
        value=_status(lambda s: round(s.budget_kwh, 3)),
    ),
    HeadroomSensorDescription(
        key="headroom",
        native_unit_of_measurement=UnitOfPower.KILO_WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=2,
        value=_status(lambda s: round(s.headroom_w / 1000, 3)),
    ),
    HeadroomSensorDescription(
        key="tariff_step",
        **_kwh(),
        value=_month(lambda m: m.step_limit_kwh),
    ),
    HeadroomSensorDescription(
        key="month_average",
        **_kwh(),
        value=_month(lambda m: None if m.average_kwh is None else round(m.average_kwh, 3)),
    ),
    *(
        HeadroomSensorDescription(key=f"month_peak_{n}", **_kwh(), value=_peak(n - 1))
        for n in (1, 2, 3)
    ),
    HeadroomSensorDescription(key="last_action", value=_last_action, attributes=_log_attributes),
)

CHARGER_SENSORS = (
    HeadroomSensorDescription(
        key="charger_state",
        device_class=SensorDeviceClass.ENUM,
        options=CHARGER_STATES,
        value=_view("chargers", lambda v: v.state),
        attributes=lambda rt, item: {
            "car_device_id": rt.car_device_id(item),
            "limit_changes_by_others": rt.limit_changes(item),
        },
    ),
    HeadroomSensorDescription(
        key="allocated_current",
        native_unit_of_measurement=UnitOfElectricCurrent.AMPERE,
        device_class=SensorDeviceClass.CURRENT,
        state_class=SensorStateClass.MEASUREMENT,
        value=_view("chargers", lambda v: v.allocated_a),
    ),
    HeadroomSensorDescription(key="phases", value=_view("chargers", lambda v: v.phases)),
)

CAR_SENSORS = (
    HeadroomSensorDescription(
        key="state_of_charge",
        native_unit_of_measurement=PERCENTAGE,
        device_class=SensorDeviceClass.BATTERY,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=0,
        value=_view("cars", lambda v: None if v.soc_pct is None else round(v.soc_pct, 1)),
        attributes=lambda rt, item: {
            "real": None
            if rt.status is None or item not in rt.status.cars
            else rt.status.cars[item].soc_is_real
        },
    ),
    HeadroomSensorDescription(
        key="soc_source",
        device_class=SensorDeviceClass.ENUM,
        options=["real", "assumed"],
        value=_view("cars", lambda v: "real" if v.soc_is_real else "assumed"),
    ),
    HeadroomSensorDescription(
        key="energy_needed",
        **_kwh(),
        value=_view("cars", lambda v: round(v.energy_needed_kwh, 2)),
        attributes=_finish,
    ),
    HeadroomSensorDescription(
        key="deadline",
        device_class=SensorDeviceClass.ENUM,
        options=DEADLINES,
        value=_view("cars", lambda v: _key(str(v.deadline.value))),
        attributes=_ready_by,
    ),
)

THERMOSTAT_SENSORS = (
    HeadroomSensorDescription(
        key="restore_target",
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        device_class=SensorDeviceClass.TEMPERATURE,
        value=_view("thermostats", lambda v: v.restore_target_c),
    ),
)

BY_KIND = {
    "home": HOME_SENSORS,
    SUBENTRY_CHARGER: CHARGER_SENSORS,
    SUBENTRY_CAR: CAR_SENSORS,
    SUBENTRY_THERMOSTAT: THERMOSTAT_SENSORS,
}


class HeadroomSensor(HeadroomEntity, SensorEntity):
    """One Headroom sensor."""

    entity_description: HeadroomSensorDescription

    def __init__(
        self, runtime: HeadroomRuntime, item_id: str, description: HeadroomSensorDescription
    ) -> None:
        super().__init__(runtime, item_id, description.key)
        self.entity_description = description

    @property
    def native_value(self) -> Any:
        return self.entity_description.value(self.runtime, self.item_id)

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        fn = self.entity_description.attributes
        return None if fn is None else fn(self.runtime, self.item_id)


def _make(runtime: HeadroomRuntime, item_id: str, kind: str) -> Iterable[HeadroomSensor]:
    return (HeadroomSensor(runtime, item_id, d) for d in BY_KIND.get(kind, ()))


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback
) -> None:
    """Set up the sensors."""
    registry = er.async_get(hass)
    removed = tuple(f"_{key}" for key in REMOVED_SENSORS)
    for reg in er.async_entries_for_config_entry(registry, entry.entry_id):
        if reg.domain == "sensor" and reg.unique_id.endswith(removed):
            registry.async_remove(reg.entity_id)
    add_per_item(hass, entry, async_add_entities, _make)
