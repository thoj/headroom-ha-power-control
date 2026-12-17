"""Setup flow, options and the four item flows for Headroom (E1 to E3, E5, N8, N9).

The entry holds the global settings in its options, so the options flow can change every one
of them later. Chargers, cars, loads and thermostats are subentries: each is added, edited and
removed on the integration's page (E2). Every form is checked by building the core's config
from it; the core's own message is shown when a value does not fit.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import replace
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
from .chargers.base import ChargerDriver
from .chargers.registry import DRIVERS, driver_for
from .config import Item, budget_config, control_config, next_number
from .const import (
    BUDGET_DYNAMIC,
    BUDGET_STATIC,
    CHARGER_EASEE,
    CHARGER_GENERIC,
    CHARGER_TYPES,
    CONF_ADVANCED,
    CONF_ASSUMED_SOC,
    CONF_AT_RISK_FIRST,
    CONF_BUDGET_MODE,
    CONF_CAPACITY,
    CONF_CAR,
    CONF_CEILING,
    CONF_CHARGER_TYPE,
    CONF_CONTROL_MODE,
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
    POWER_UNITS,
    SUBENTRY_CAR,
    SUBENTRY_CHARGER,
    SUBENTRY_LOAD,
    SUBENTRY_THERMOSTAT,
    VOLTAGES,
)
from .core.const import MAX_HOUR_IMPORT_KWH
from .form import entity_picker, number_field, select_field, unit_ok

MAX_PEAKS = 3


# ---------------------------------------------------------------- helpers


def _notify_targets(hass: HomeAssistant) -> list[str]:
    return sorted(f"notify.{name}" for name in hass.services.async_services_for_domain("notify"))


def _clean(user_input: Mapping[str, Any]) -> dict[str, Any]:
    """Drop empty optional fields, so a cleared field means none."""
    return {k: v for k, v in user_input.items() if v not in (None, "", [])}


# ---------------------------------------------------------------- global settings


def _settings_schema(hass: HomeAssistant, options: bool) -> vol.Schema:
    fields: dict[Any, Any] = {
        vol.Required(CONF_POWER): entity_picker(hass, POWER_UNITS, "power"),
        vol.Optional(CONF_HOUR): entity_picker(hass, ENERGY_UNITS, "energy"),
        vol.Optional(CONF_THRESHOLD): entity_picker(hass, ENERGY_UNITS, "energy"),
        vol.Optional(CONF_PEAKS): entity_picker(hass, ENERGY_UNITS, "energy", multiple=True),
        vol.Required(CONF_BUDGET_MODE, default=BUDGET_STATIC): select_field(
            [BUDGET_STATIC, BUDGET_DYNAMIC], CONF_BUDGET_MODE
        ),
        # No default: the user always enters the hour budget (decided 2026-12-14).
        vol.Required(CONF_HOUR_BUDGET): number_field(0.5, 100, 0.1, "kWh"),
        vol.Required(CONF_MARGIN, default=0.3): number_field(0, 5, 0.1, "kWh"),
        vol.Required(CONF_TARIFF_STEPS, default=DEFAULT_TARIFF_STEPS_TEXT): sel.TextSelector(),
        vol.Optional(CONF_CEILING): number_field(0.5, 100, 0.1, "kWh"),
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
            vol.Optional(CONF_OFFLINE_LIMIT): number_field(6, 32, 1, "A"),
        }
        # N9: a short window for tests against a real instance, folded away from everyone
        # else. A section, since Home Assistant drops show_advanced_options in 2027.6.
        fields[vol.Optional(CONF_ADVANCED)] = section(
            vol.Schema(
                {
                    vol.Required(CONF_WINDOW_MIN, default=DEFAULT_WINDOW_MIN): number_field(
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
    if not unit_ok(hass, settings.get(CONF_POWER), POWER_UNITS):
        errors[CONF_POWER] = "bad_power_unit"
    for key in (CONF_HOUR, CONF_THRESHOLD):
        if not unit_ok(hass, settings.get(key), ENERGY_UNITS):
            errors[key] = "bad_energy_unit"
    if CONF_HOUR not in errors and (hour := settings.get(CONF_HOUR)):
        value = readers.number(hass.states.get(hour), ENERGY_UNITS)
        if value is not None and value > MAX_HOUR_IMPORT_KWH:  # M2: a lifetime total.
            errors[CONF_HOUR] = "not_an_hour_counter"
    peaks = settings.get(CONF_PEAKS) or []
    if len(peaks) > MAX_PEAKS:
        errors[CONF_PEAKS] = "too_many_peaks"
    elif not all(unit_ok(hass, p, ENERGY_UNITS) for p in peaks):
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
    """Every global setting (N8, N9), and the shed order and charger priority on one screen
    each (E5). The two order screens are offered once there are two or more to order."""

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """A menu, or straight to the settings when there is nothing to order."""
        items = _items(self.config_entry)
        menu = ["settings"]
        if len(_shed_items(items)) > 1:
            menu.append("shed_order")
        if len(_chargers(items)) > 1:
            menu.append("charger_priority")
        if len(menu) == 1:
            return await self.async_step_settings()
        return self.async_show_menu(step_id="init", menu_options=menu)

    async def async_step_settings(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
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
            step_id="settings",
            data_schema=self.add_suggested_values_to_schema(schema, shown),
            errors=errors,
            description_placeholders={"steps": DEFAULT_TARIFF_STEPS_TEXT, "error": message},
        )

    async def async_step_shed_order(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """E5, L3, T5: every load and thermostat in one list, dragged into order."""
        items = _shed_items(_items(self.config_entry))
        entities = list(dict.fromkeys(str(i.data[CONF_ENTITY]) for i in items))
        errors: dict[str, str] = {}
        if user_input is not None:
            picked = list(user_input.get(CONF_SHED_ORDER) or [])
            if sorted(picked) != sorted(entities):
                errors[CONF_SHED_ORDER] = "keep_every_item"
            else:
                # Items that share one entity keep their order between them.
                ordered = [i for e in picked for i in items if i.data[CONF_ENTITY] == e]
                self._save_items({i.id: {CONF_SHED_ORDER: n} for n, i in enumerate(ordered, 1)})
                return self.async_create_entry(data=dict(self.config_entry.options))
        schema = vol.Schema(
            {
                vol.Required(CONF_SHED_ORDER, default=entities): sel.EntitySelector(
                    sel.EntitySelectorConfig(include_entities=entities, multiple=True, reorder=True)
                )
            }
        )
        rows = "\n".join(
            _row(n, i.title, f"`{i.data[CONF_ENTITY]}`", f"{float(i.data[CONF_RATED_W]):g} W")
            for n, i in enumerate(items, 1)
        )
        return self.async_show_form(
            step_id="shed_order",
            data_schema=self.add_suggested_values_to_schema(
                schema, user_input or {CONF_SHED_ORDER: entities}
            ),
            errors=errors,
            description_placeholders={"rows": rows},
        )

    async def async_step_charger_priority(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """E5, C13 to C15: every charger's priority in one form. Equal numbers share evenly."""
        items = _items(self.config_entry)
        chargers = _chargers(items)
        fields = _labels(chargers)
        runtime = getattr(self.config_entry, "runtime_data", None)

        def shown(item: Item) -> int:
            value = None if runtime is None else runtime.value(CONF_PRIORITY, item.id)
            return int(item.data.get(CONF_PRIORITY, 1) if value is None else value)

        errors: dict[str, str] = {}
        message = ""
        if user_input is not None:
            wanted = {i.id: int(user_input[fields[i.id]]) for i in chargers}
            changed = [
                replace(i, data={**i.data, CONF_PRIORITY: wanted[i.id]}) if i.id in wanted else i
                for i in items
            ]
            try:
                control_config(dict(self.config_entry.options), changed)
            except ValueError as error:
                errors["base"], message = "invalid", str(error)
            else:
                if runtime is not None:  # The form showed the values in use: they replace
                    await runtime.async_forget_values(CONF_PRIORITY, list(wanted))  # E4's.
                self._save_items({k: {CONF_PRIORITY: v} for k, v in wanted.items()})
                return self.async_create_entry(data=dict(self.config_entry.options))
        schema = vol.Schema(
            {vol.Required(fields[i.id], default=shown(i)): number_field(1, 99) for i in chargers}
        )
        cars = {i.id: i.title for i in items if i.type == SUBENTRY_CAR}
        rows = "\n".join(
            _row(
                shown(i),
                i.title,
                f"{i.data.get(CONF_MIN_A, 6)}–{i.data.get(CONF_MAX_A, 16)} A",  # noqa: RUF001
                _cell(cars.get(str(i.data.get(CONF_CAR)), "")),
            )
            for i in sorted(chargers, key=shown)
        )
        return self.async_show_form(
            step_id="charger_priority",
            data_schema=self.add_suggested_values_to_schema(
                schema, user_input or {fields[i.id]: shown(i) for i in chargers}
            ),
            errors=errors,
            description_placeholders={"rows": rows, "error": message},
        )

    def _save_items(self, changes: Mapping[str, Mapping[str, Any]]) -> None:
        """Write the new numbers into the items. The entry reloads once (``_async_reload``)."""
        entry = self.config_entry
        for item_id, change in changes.items():
            subentry = entry.subentries[item_id]
            self.hass.config_entries.async_update_subentry(
                entry, subentry, data=dict(subentry.data) | dict(change)
            )


SHED_KINDS = (SUBENTRY_LOAD, SUBENTRY_THERMOSTAT)


def _shed_items(items: list[Item]) -> list[Item]:
    """Loads and thermostats in shed order. Ties go as the core breaks them: loads first, then
    thermostats, each in the order added."""
    return sorted(
        (i for i in items if i.type in SHED_KINDS),
        key=lambda i: (int(i.data.get(CONF_SHED_ORDER, 1)), SHED_KINDS.index(i.type)),
    )


def _chargers(items: list[Item]) -> list[Item]:
    return [i for i in items if i.type == SUBENTRY_CHARGER]


def _labels(chargers: list[Item]) -> dict[str, str]:
    """A field per charger, named by the charger: the form shows the name as its label."""
    labels: dict[str, str] = {}
    for item in chargers:
        label, n = item.title, 1
        while label in labels.values():
            n += 1
            label = f"{item.title} ({n})"
        labels[item.id] = label
    return labels


def _row(number: int, name: str, *cells: str) -> str:
    """A row of the read-only table above an order form."""
    return "| " + " | ".join([str(number), _cell(name), *cells]) + " |"


def _cell(text: str) -> str:
    """Text for a cell of a Markdown table."""
    return text.replace("|", "\\|")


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
                vol.Required(CONF_CAPACITY): number_field(1, 250, 0.1, "kWh"),
                vol.Optional(CONF_SOC): entity_picker(self.hass, {"%": 1.0}, "battery"),
                vol.Required(CONF_ASSUMED_SOC, default=40): number_field(0, 100, 1, "%"),
                vol.Required(CONF_TARGET, default=80): number_field(50, 100, 1, "%"),
                vol.Required(CONF_READY_BY, default="07:00:00"): sel.TimeSelector(),
                vol.Required(CONF_EFFICIENCY, default=90): number_field(70, 100, 1, "%"),
                vol.Optional(CONF_NOT_BEFORE): sel.TimeSelector(),
            }
        )

    def _check_units(self, data: Mapping[str, Any]) -> dict[str, str]:
        return {} if unit_ok(self.hass, data.get(CONF_SOC), {"%": 1.0}) else {CONF_SOC: "bad_soc"}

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
        vol.Required(CONF_RATED_W): number_field(1, 50000, 1, "W"),
        vol.Optional(CONF_ITEM_POWER): entity_picker(hass, POWER_UNITS, "power"),
        vol.Required(CONF_SHED_ORDER, default=order): number_field(1, 99),
    }


class LoadFlow(_ItemFlow):
    """One sheddable switch (L1 to L9)."""

    kind = SUBENTRY_LOAD

    def _schema(self) -> vol.Schema:
        order = self._next(CONF_SHED_ORDER, (SUBENTRY_LOAD, SUBENTRY_THERMOSTAT))
        return vol.Schema(
            _shed_fields(self.hass, "switch", order)
            | {
                vol.Required(CONF_MIN_OFF, default=5): number_field(0, 1440, 1, "min"),
                vol.Required(CONF_MAX_OFF, default=60): number_field(0, 1440, 1, "min"),
                vol.Required(CONF_MIN_ON, default=15): number_field(0, 1440, 1, "min"),
            }
        )

    def _check_units(self, data: Mapping[str, Any]) -> dict[str, str]:
        ok = unit_ok(self.hass, data.get(CONF_ITEM_POWER), POWER_UNITS)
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
                vol.Required(CONF_TURN_DOWN, default=3): number_field(1, 10, 0.5, "°C"),
                vol.Optional(CONF_SETBACK): number_field(5, 30, 0.5, "°C"),
                vol.Required(CONF_LOWEST, default=16): number_field(5, 30, 0.5, "°C"),
                vol.Required(CONF_MAX_DOWN, default=60): number_field(1, 1440, 1, "min"),
                vol.Required(CONF_MIN_NORMAL, default=15): number_field(0, 1440, 1, "min"),
            }
        )


class ChargerFlow(_ItemFlow):
    """One charger (C1 to C18, G1): its type first, then its settings and entities."""

    kind = SUBENTRY_CHARGER

    def __init__(self) -> None:
        super().__init__()
        self._data: dict[str, Any] = {}
        self._driver: ChargerDriver = DRIVERS[CHARGER_EASEE]

    def _settings_schema(self, driver: ChargerDriver) -> vol.Schema:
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
                **driver.fields(self.hass),
                vol.Required(CONF_PHASE_MODE, default="three"): select_field(
                    list(driver.phase_modes), CONF_PHASE_MODE
                ),
                vol.Required(CONF_VOLTAGE, default="400"): select_field(list(VOLTAGES), "voltage"),
                vol.Required(CONF_MIN_A, default=6): number_field(6, 32, 1, "A"),
                vol.Required(CONF_MAX_A, default=16): number_field(6, 32, 1, "A"),
                vol.Required(
                    CONF_PRIORITY, default=self._next(CONF_PRIORITY, (SUBENTRY_CHARGER,))
                ): number_field(1, 99),
                vol.Required(CONF_CAR, default=NO_CAR): select_field(cars, None),
                vol.Required(CONF_CONTROL_MODE, default="full"): select_field(
                    list(CONTROL_MODES), CONF_CONTROL_MODE
                ),
            }
        )

    def _taken(self, key: str, value: Any, item_id: str | None) -> bool:
        return any(
            i.type == SUBENTRY_CHARGER and i.id != item_id and i.data.get(key) == value
            for i in _items(self._get_entry())
        )

    async def _settings(
        self, driver: ChargerDriver, step: str, user_input: dict[str, Any] | None
    ) -> SubentryFlowResult:
        reconfiguring = self.source == "reconfigure"
        item_id = self._get_reconfigure_subentry().subentry_id if reconfiguring else None
        values: Mapping[str, Any] = dict(self._get_reconfigure_subentry().data) if item_id else {}
        errors: dict[str, str] = {}
        message = ""
        if user_input is not None:
            data = _clean(user_input) | {CONF_CHARGER_TYPE: driver.key}
            errors = driver.check(self.hass, data)
            if not errors and self._taken(driver.identity, data[driver.identity], item_id):
                errors[driver.identity] = "already_added"
            if not errors:
                errors, message = self._check(data, item_id)
            if not errors:
                if values.get(driver.identity) == data[driver.identity]:  # Keep its entities.
                    data |= {k: values[k] for k in driver.kept if k in values}
                self._data, self._driver = driver.finish(self.hass, data), driver
                if driver.entities_schema(self.hass, data) is not None:
                    return await self.async_step_entities()
                return self._save(self._data, "reconfigure" if reconfiguring else "user")
            values = user_input
        return self._form(step, self._settings_schema(driver), values, errors, message)

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> SubentryFlowResult:
        """Add a charger: first its type."""
        return self.async_show_menu(step_id="user", menu_options=list(CHARGER_TYPES))

    async def async_step_easee(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        """Add an Easee charger."""
        return await self._settings(DRIVERS[CHARGER_EASEE], "easee", user_input)

    async def async_step_generic(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        """Add a charger that a number entity controls."""
        return await self._settings(DRIVERS[CHARGER_GENERIC], "generic", user_input)

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        """Change a charger, in the form of its type."""
        if driver_for(self._get_reconfigure_subentry().data).key == CHARGER_GENERIC:
            return await self.async_step_reconfigure_generic(user_input)
        return await self._settings(DRIVERS[CHARGER_EASEE], "reconfigure", user_input)

    async def async_step_reconfigure_generic(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        """Change a charger that a number entity controls."""
        return await self._settings(DRIVERS[CHARGER_GENERIC], "reconfigure_generic", user_input)

    async def async_step_entities(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        """The charger's entities, found from its device when possible (Easee)."""
        driver = self._driver
        errors: dict[str, str] = {}
        if user_input is not None:
            errors = driver.check_entities(self.hass, user_input)
            if not errors:
                data = self._data | user_input
                return self._save(data, "reconfigure" if self.source == "reconfigure" else "user")
        schema = driver.entities_schema(self.hass, self._data)
        assert schema is not None
        return self._form(
            "entities",
            schema,
            user_input or driver.entities_suggested(self.hass, self._data),
            errors,
            "",
        )
