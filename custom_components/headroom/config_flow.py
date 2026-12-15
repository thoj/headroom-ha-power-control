"""Setup flow, options and the four item flows for Headroom (E1 to E3, N8, N9).

The entry holds the global settings in its options, so the options flow can change every one
of them later. Chargers, cars, loads and thermostats are subentries: each is added, edited and
removed on the integration's page (E2). Every form is checked by building the core's config
from it; the core's own message is shown when a value does not fit.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

import probatio as vol
from homeassistant.config_entries import (
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    ConfigSubentryFlow,
    OptionsFlow,
    SubentryFlowResult,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.data_entry_flow import section
from homeassistant.helpers import selector as sel

from . import readers
from .config import Item, budget_config, control_config, next_number
from .const import (
    BUDGET_DYNAMIC,
    BUDGET_STATIC,
    CONF_ADVANCED,
    CONF_ASSUMED_SOC,
    CONF_AT_RISK_FIRST,
    CONF_BUDGET_MODE,
    CONF_CAPACITY,
    CONF_CAR,
    CONF_CEILING,
    CONF_CONTROL_MODE,
    CONF_DEVICE,
    CONF_DRY_RUN,
    CONF_EFFICIENCY,
    CONF_ENTITY,
    CONF_HOUR,
    CONF_HOUR_BUDGET,
    CONF_ITEM_POWER,
    CONF_LOWEST,
    CONF_MARGIN,
    CONF_MAX_A,
    CONF_MAX_DOWN,
    CONF_MAX_OFF,
    CONF_MIN_A,
    CONF_MIN_NORMAL,
    CONF_MIN_OFF,
    CONF_MIN_ON,
    CONF_NAME,
    CONF_NOT_BEFORE,
    CONF_NOTIFY,
    CONF_OFFLINE_LIMIT,
    CONF_PEAKS,
    CONF_PHASE_MODE,
    CONF_POWER,
    CONF_PRIORITY,
    CONF_RATED_W,
    CONF_READY_BY,
    CONF_SAFETY_NET,
    CONF_SETBACK,
    CONF_SHED_AFTER_PAUSE,
    CONF_SHED_ORDER,
    CONF_SOC,
    CONF_STATUS,
    CONF_TARGET,
    CONF_TARIFF_STEPS,
    CONF_THRESHOLD,
    CONF_TURN_DOWN,
    CONF_VOLTAGE,
    CONF_WINDOW_MIN,
    CONTROL_MODES,
    DEFAULT_TARIFF_STEPS_TEXT,
    DEFAULT_WINDOW_MIN,
    DOMAIN,
    ENERGY_UNITS,
    NO_CAR,
    PHASE_MODES,
    POWER_UNITS,
    SUBENTRY_CAR,
    SUBENTRY_CHARGER,
    SUBENTRY_LOAD,
    SUBENTRY_THERMOSTAT,
    VOLTAGES,
)
from .core.const import MAX_HOUR_IMPORT_KWH
from .devices import charger_entities, device_sensors, is_easee_charger
from .easee import DOMAIN as EASEE_DOMAIN

MAX_PEAKS = 3


# ---------------------------------------------------------------- selectors


def _number(
    low: float, high: float, step: float = 1, unit: str | None = None, box: bool = True
) -> sel.NumberSelector:
    config = sel.NumberSelectorConfig(min=low, max=high, step=step)
    if unit:
        config["unit_of_measurement"] = unit
    if box:
        config["mode"] = sel.NumberSelectorMode.BOX
    return sel.NumberSelector(config)


def _select(options: list[str] | list[sel.SelectOptionDict], key: str | None) -> sel.SelectSelector:
    config = sel.SelectSelectorConfig(options=options, mode=sel.SelectSelectorMode.DROPDOWN)
    if key:
        config["translation_key"] = key
    return sel.SelectSelector(config)


def _sensors_with_unit(hass: HomeAssistant, units: Mapping[str, float]) -> list[str]:
    return sorted(
        s.entity_id
        for s in hass.states.async_all("sensor")
        if s.attributes.get("unit_of_measurement") in units
    )


def _entity_picker(
    hass: HomeAssistant,
    units: Mapping[str, float] | None = None,
    device_class: str | None = None,
    domain: str = "sensor",
    multiple: bool = False,
) -> sel.EntitySelector:
    """A picker that offers only entities that fit (E3).

    A device class filter alone hides sensors with the right unit but no device class (the
    probe found such sensors), so the offer is every sensor whose unit fits, when there is any.
    """
    config = sel.EntitySelectorConfig(domain=domain, multiple=multiple)
    if units is not None and (fitting := _sensors_with_unit(hass, units)):
        config["include_entities"] = fitting
    elif device_class is not None:
        config["device_class"] = device_class
    return sel.EntitySelector(config)


def _unit_ok(hass: HomeAssistant, entity_id: str | None, units: Mapping[str, float]) -> bool:
    if not entity_id:
        return True
    state = hass.states.get(entity_id)
    return state is not None and state.attributes.get("unit_of_measurement") in units


def _notify_targets(hass: HomeAssistant) -> list[str]:
    return sorted(f"notify.{name}" for name in hass.services.async_services_for_domain("notify"))


def _clean(user_input: Mapping[str, Any]) -> dict[str, Any]:
    """Drop empty optional fields, so a cleared field means none."""
    return {k: v for k, v in user_input.items() if v not in (None, "", [])}


# ---------------------------------------------------------------- global settings


def _settings_schema(hass: HomeAssistant, options: bool) -> vol.Schema:
    fields: dict[Any, Any] = {
        vol.Required(CONF_POWER): _entity_picker(hass, POWER_UNITS, "power"),
        vol.Optional(CONF_HOUR): _entity_picker(hass, ENERGY_UNITS, "energy"),
        vol.Optional(CONF_THRESHOLD): _entity_picker(hass, ENERGY_UNITS, "energy"),
        vol.Optional(CONF_PEAKS): _entity_picker(hass, ENERGY_UNITS, "energy", multiple=True),
        vol.Required(CONF_BUDGET_MODE, default=BUDGET_STATIC): _select(
            [BUDGET_STATIC, BUDGET_DYNAMIC], CONF_BUDGET_MODE
        ),
        # No default: the user always enters the hour budget (decided 2026-12-14).
        vol.Required(CONF_HOUR_BUDGET): _number(0.5, 100, 0.1, "kWh"),
        vol.Required(CONF_MARGIN, default=0.3): _number(0, 5, 0.1, "kWh"),
        vol.Required(CONF_TARIFF_STEPS, default=DEFAULT_TARIFF_STEPS_TEXT): sel.TextSelector(),
        vol.Optional(CONF_CEILING): _number(0.5, 100, 0.1, "kWh"),
        vol.Optional(CONF_NOTIFY): sel.SelectSelector(
            sel.SelectSelectorConfig(
                options=_notify_targets(hass),
                custom_value=True,
                mode=sel.SelectSelectorMode.DROPDOWN,
            )
        ),
    }
    if options:
        fields |= {
            vol.Required(CONF_DRY_RUN, default=False): sel.BooleanSelector(),
            vol.Required(CONF_SHED_AFTER_PAUSE, default=False): sel.BooleanSelector(),
            vol.Required(CONF_AT_RISK_FIRST, default=True): sel.BooleanSelector(),
            vol.Required(CONF_SAFETY_NET, default=True): sel.BooleanSelector(),
            vol.Optional(CONF_OFFLINE_LIMIT): _number(6, 32, 1, "A"),
        }
        # N9: a short window for tests against a real instance, folded away from everyone
        # else. A section, since Home Assistant drops show_advanced_options in 2027.6.
        fields[vol.Optional(CONF_ADVANCED)] = section(
            vol.Schema(
                {
                    vol.Required(CONF_WINDOW_MIN, default=DEFAULT_WINDOW_MIN): _number(
                        1, 1440, 1, "min"
                    )
                }
            ),
            {"collapsed": True},
        )
    return vol.Schema(fields)


def _check_settings(hass: HomeAssistant, settings: Mapping[str, Any]) -> tuple[dict[str, str], str]:
    """Errors per field, and the core's message for the "invalid" error."""
    errors: dict[str, str] = {}
    if not _unit_ok(hass, settings.get(CONF_POWER), POWER_UNITS):
        errors[CONF_POWER] = "bad_power_unit"
    for key in (CONF_HOUR, CONF_THRESHOLD):
        if not _unit_ok(hass, settings.get(key), ENERGY_UNITS):
            errors[key] = "bad_energy_unit"
    if CONF_HOUR not in errors and (hour := settings.get(CONF_HOUR)):
        value = readers.number(hass.states.get(hour), ENERGY_UNITS)
        if value is not None and value > MAX_HOUR_IMPORT_KWH:  # M2: a lifetime total.
            errors[CONF_HOUR] = "not_an_hour_counter"
    peaks = settings.get(CONF_PEAKS) or []
    if len(peaks) > MAX_PEAKS:
        errors[CONF_PEAKS] = "too_many_peaks"
    elif not all(_unit_ok(hass, p, ENERGY_UNITS) for p in peaks):
        errors[CONF_PEAKS] = "bad_energy_unit"
    message = ""
    if not errors:
        try:
            budget_config(settings)
        except ValueError as error:
            errors["base"], message = "invalid", str(error)
    return errors, message


class HeadroomConfigFlow(ConfigFlow, domain=DOMAIN):
    """Set up Headroom from the UI. No YAML (E1)."""

    VERSION = 1

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """The meter entities and the hour budget: all a working install needs."""
        errors: dict[str, str] = {}
        message = ""
        if user_input is not None:
            settings = _clean(user_input)
            errors, message = _check_settings(self.hass, settings)
            if not errors:
                return self.async_create_entry(title="Headroom", data={}, options=settings)
        schema = _settings_schema(self.hass, options=False)
        return self.async_show_form(
            step_id="user",
            data_schema=self.add_suggested_values_to_schema(schema, user_input or {}),
            errors=errors,
            description_placeholders={"steps": DEFAULT_TARIFF_STEPS_TEXT, "error": message},
        )

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> HeadroomOptionsFlow:
        """Return the options flow."""
        return HeadroomOptionsFlow()

    @classmethod
    @callback
    def async_get_supported_subentry_types(
        cls, config_entry: ConfigEntry
    ) -> dict[str, type[ConfigSubentryFlow]]:
        """Chargers, cars, loads and thermostats (E2)."""
        return {
            SUBENTRY_CHARGER: ChargerFlow,
            SUBENTRY_CAR: CarFlow,
            SUBENTRY_LOAD: LoadFlow,
            SUBENTRY_THERMOSTAT: ThermostatFlow,
        }


class HeadroomOptionsFlow(OptionsFlow):
    """Every global setting, plus dry run (N8) and, folded away, the window (N9)."""

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Edit the global settings. Saving reloads the entry (its update listener)."""
        errors: dict[str, str] = {}
        message = ""
        current = dict(self.config_entry.options)
        if user_input is not None:
            settings = _clean({k: v for k, v in user_input.items() if k != CONF_ADVANCED})
            if CONF_ADVANCED in user_input:
                settings |= _clean(user_input[CONF_ADVANCED])
            elif CONF_WINDOW_MIN in current:
                settings[CONF_WINDOW_MIN] = current[CONF_WINDOW_MIN]  # Not sent: kept.
            errors, message = _check_settings(self.hass, settings)
            if not errors:
                return self.async_create_entry(data=settings)
        schema = _settings_schema(self.hass, options=True)
        shown = user_input or {
            **current,
            CONF_ADVANCED: {CONF_WINDOW_MIN: current.get(CONF_WINDOW_MIN, DEFAULT_WINDOW_MIN)},
        }
        return self.async_show_form(
            step_id="init",
            data_schema=self.add_suggested_values_to_schema(schema, shown),
            errors=errors,
            description_placeholders={"steps": DEFAULT_TARIFF_STEPS_TEXT, "error": message},
        )


# ---------------------------------------------------------------- items


def _items(entry: ConfigEntry) -> list[Item]:
    return [
        Item(sid, s.subentry_type, s.title, dict(s.data)) for sid, s in entry.subentries.items()
    ]


class _ItemFlow(ConfigSubentryFlow):
    """Shared by the four item flows: check the whole install, then save."""

    kind: str

    def _check(self, data: Mapping[str, Any], item_id: str | None) -> tuple[dict[str, str], str]:
        entry = self._get_entry()
        items = [i for i in _items(entry) if i.id != item_id]
        items.append(Item(item_id or "new", self.kind, str(data[CONF_NAME]), data))
        try:
            control_config(dict(entry.options), items)
        except ValueError as error:
            return {"base": "invalid"}, str(error)
        return {}, ""

    def _save(self, data: dict[str, Any], step: str) -> SubentryFlowResult:
        if step == "reconfigure":
            return self.async_update_and_abort(
                self._get_entry(),
                self._get_reconfigure_subentry(),
                title=data[CONF_NAME],
                data=data,
            )
        return self.async_create_entry(title=data[CONF_NAME], data=data)

    def _form(
        self,
        step: str,
        schema: vol.Schema,
        values: Mapping[str, Any],
        errors: dict[str, str],
        message: str,
    ) -> SubentryFlowResult:
        return self.async_show_form(
            step_id=step,
            data_schema=self.add_suggested_values_to_schema(schema, values),
            errors=errors,
            description_placeholders={"error": message},
        )

    def _next(self, key: str, types: tuple[str, ...]) -> int:
        return next_number(_items(self._get_entry()), types, key)

    async def _simple(self, step: str, user_input: dict[str, Any] | None) -> SubentryFlowResult:
        """One form, for cars, loads and thermostats."""
        item_id = self._get_reconfigure_subentry().subentry_id if step == "reconfigure" else None
        values: Mapping[str, Any] = dict(self._get_reconfigure_subentry().data) if item_id else {}
        errors: dict[str, str] = {}
        message = ""
        if user_input is not None:
            data = _clean(user_input)
            errors = self._check_units(data)
            if not errors:
                errors, message = self._check(data, item_id)
            if not errors:
                return self._save(data, step)
            values = user_input
        return self._form(step, self._schema(), values, errors, message)

    def _schema(self) -> vol.Schema:
        raise NotImplementedError

    def _check_units(self, data: Mapping[str, Any]) -> dict[str, str]:
        return {}


class CarFlow(_ItemFlow):
    """One car (S1 to S12)."""

    kind = SUBENTRY_CAR

    def _schema(self) -> vol.Schema:
        return vol.Schema(
            {
                vol.Required(CONF_NAME): sel.TextSelector(),
                vol.Required(CONF_CAPACITY): _number(1, 250, 0.1, "kWh"),
                vol.Optional(CONF_SOC): _entity_picker(self.hass, {"%": 1.0}, "battery"),
                vol.Required(CONF_ASSUMED_SOC, default=40): _number(0, 100, 1, "%"),
                vol.Required(CONF_TARGET, default=80): _number(50, 100, 1, "%"),
                vol.Required(CONF_READY_BY, default="07:00:00"): sel.TimeSelector(),
                vol.Required(CONF_EFFICIENCY, default=90): _number(70, 100, 1, "%"),
                vol.Optional(CONF_NOT_BEFORE): sel.TimeSelector(),
            }
        )

    def _check_units(self, data: Mapping[str, Any]) -> dict[str, str]:
        return {} if _unit_ok(self.hass, data.get(CONF_SOC), {"%": 1.0}) else {CONF_SOC: "bad_soc"}

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> SubentryFlowResult:
        """Add a car."""
        return await self._simple("user", user_input)

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        """Change a car."""
        return await self._simple("reconfigure", user_input)


def _shed_fields(hass: HomeAssistant, entity_domain: str, order: int) -> dict[Any, Any]:
    return {
        vol.Required(CONF_NAME): sel.TextSelector(),
        vol.Required(CONF_ENTITY): sel.EntitySelector(
            sel.EntitySelectorConfig(domain=entity_domain)
        ),
        vol.Required(CONF_RATED_W): _number(1, 50000, 1, "W"),
        vol.Optional(CONF_ITEM_POWER): _entity_picker(hass, POWER_UNITS, "power"),
        vol.Required(CONF_SHED_ORDER, default=order): _number(1, 99),
    }


class LoadFlow(_ItemFlow):
    """One sheddable switch (L1 to L9)."""

    kind = SUBENTRY_LOAD

    def _schema(self) -> vol.Schema:
        order = self._next(CONF_SHED_ORDER, (SUBENTRY_LOAD, SUBENTRY_THERMOSTAT))
        return vol.Schema(
            _shed_fields(self.hass, "switch", order)
            | {
                vol.Required(CONF_MIN_OFF, default=5): _number(0, 1440, 1, "min"),
                vol.Required(CONF_MAX_OFF, default=60): _number(0, 1440, 1, "min"),
                vol.Required(CONF_MIN_ON, default=15): _number(0, 1440, 1, "min"),
            }
        )

    def _check_units(self, data: Mapping[str, Any]) -> dict[str, str]:
        ok = _unit_ok(self.hass, data.get(CONF_ITEM_POWER), POWER_UNITS)
        return {} if ok else {CONF_ITEM_POWER: "bad_power_unit"}

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> SubentryFlowResult:
        """Add a load."""
        return await self._simple("user", user_input)

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        """Change a load."""
        return await self._simple("reconfigure", user_input)


class ThermostatFlow(LoadFlow):
    """One climate entity in heating mode (T1 to T8)."""

    kind = SUBENTRY_THERMOSTAT

    def _schema(self) -> vol.Schema:
        order = self._next(CONF_SHED_ORDER, (SUBENTRY_LOAD, SUBENTRY_THERMOSTAT))
        return vol.Schema(
            _shed_fields(self.hass, "climate", order)
            | {
                vol.Required(CONF_TURN_DOWN, default=3): _number(1, 10, 0.5, "°C"),
                vol.Optional(CONF_SETBACK): _number(5, 30, 0.5, "°C"),
                vol.Required(CONF_LOWEST, default=16): _number(5, 30, 0.5, "°C"),
                vol.Required(CONF_MAX_DOWN, default=60): _number(1, 1440, 1, "min"),
                vol.Required(CONF_MIN_NORMAL, default=15): _number(0, 1440, 1, "min"),
            }
        )


class ChargerFlow(_ItemFlow):
    """One Easee charger (C1 to C18): its settings, then its status and power entities."""

    kind = SUBENTRY_CHARGER

    def __init__(self) -> None:
        super().__init__()
        self._data: dict[str, Any] = {}

    def _settings_schema(self) -> vol.Schema:
        entry = self._get_entry()
        cars: list[sel.SelectOptionDict] = [{"value": NO_CAR, "label": "—"}]
        cars += [
            {"value": sid, "label": s.title}
            for sid, s in entry.subentries.items()
            if s.subentry_type == SUBENTRY_CAR
        ]
        return vol.Schema(
            {
                vol.Required(CONF_NAME): sel.TextSelector(),
                vol.Required(CONF_DEVICE): sel.DeviceSelector(
                    sel.DeviceSelectorConfig(
                        filter=sel.DeviceFilterSelectorConfig(integration=EASEE_DOMAIN)
                    )
                ),
                vol.Required(CONF_PHASE_MODE, default="three"): _select(
                    list(PHASE_MODES), CONF_PHASE_MODE
                ),
                vol.Required(CONF_VOLTAGE, default="230"): _select(list(VOLTAGES), None),
                vol.Required(CONF_MIN_A, default=6): _number(6, 32, 1, "A"),
                vol.Required(CONF_MAX_A, default=16): _number(6, 32, 1, "A"),
                vol.Required(
                    CONF_PRIORITY, default=self._next(CONF_PRIORITY, (SUBENTRY_CHARGER,))
                ): _number(1, 99),
                vol.Required(CONF_CAR, default=NO_CAR): _select(cars, None),
                vol.Required(CONF_CONTROL_MODE, default="full"): _select(
                    list(CONTROL_MODES), CONF_CONTROL_MODE
                ),
            }
        )

    def _entities_schema(self, device_id: str) -> vol.Schema:
        sensors = device_sensors(self.hass, device_id)
        config = sel.EntitySelectorConfig(domain="sensor")
        if sensors:
            config["include_entities"] = sensors
        return vol.Schema(
            {
                vol.Required(CONF_STATUS): sel.EntitySelector(config),
                vol.Required(CONF_ITEM_POWER): sel.EntitySelector(config),
            }
        )

    def _taken(self, device_id: str, item_id: str | None) -> bool:
        return any(
            i.type == SUBENTRY_CHARGER and i.id != item_id and i.data.get(CONF_DEVICE) == device_id
            for i in _items(self._get_entry())
        )

    async def _settings(self, step: str, user_input: dict[str, Any] | None) -> SubentryFlowResult:
        item_id = self._get_reconfigure_subentry().subentry_id if step == "reconfigure" else None
        values: Mapping[str, Any] = dict(self._get_reconfigure_subentry().data) if item_id else {}
        errors: dict[str, str] = {}
        message = ""
        if user_input is not None:
            data = _clean(user_input)
            device_id = str(data[CONF_DEVICE])
            if not is_easee_charger(self.hass, device_id):
                errors[CONF_DEVICE] = "not_easee"
            elif self._taken(device_id, item_id):
                errors[CONF_DEVICE] = "already_added"
            else:
                errors, message = self._check(data, item_id)
            if not errors:
                if values.get(CONF_DEVICE) == device_id:  # Same charger: keep its entities.
                    data |= {k: values[k] for k in (CONF_STATUS, CONF_ITEM_POWER) if k in values}
                self._data = data
                return await self.async_step_entities()
            values = user_input
        return self._form(step, self._settings_schema(), values, errors, message)

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> SubentryFlowResult:
        """Add a charger."""
        return await self._settings("user", user_input)

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        """Change a charger."""
        return await self._settings("reconfigure", user_input)

    async def async_step_entities(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        """The charger's status and power entities, found from the device when possible."""
        device_id = str(self._data[CONF_DEVICE])
        errors: dict[str, str] = {}
        if user_input is not None:
            if not _unit_ok(self.hass, user_input[CONF_ITEM_POWER], POWER_UNITS):
                errors[CONF_ITEM_POWER] = "bad_power_unit"
            else:
                data = self._data | user_input
                return self._save(data, "reconfigure" if self.source == "reconfigure" else "user")
        roles = charger_entities(self.hass, device_id)
        suggested = {
            CONF_STATUS: self._data.get(CONF_STATUS, roles.get("status")),
            CONF_ITEM_POWER: self._data.get(CONF_ITEM_POWER, roles.get("power")),
        }
        return self._form(
            "entities",
            self._entities_schema(device_id),
            user_input or {k: v for k, v in suggested.items() if v},
            errors,
            "",
        )
