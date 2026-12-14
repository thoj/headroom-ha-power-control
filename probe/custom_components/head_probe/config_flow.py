"""Config flow, options flow and subentry flows for the Headroom probe (Q4, Q5)."""

from __future__ import annotations

from typing import Any

import voluptuous as vol
from homeassistant.config_entries import (
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    ConfigSubentryFlow,
    OptionsFlow,
    SubentryFlowResult,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import selector as sel

from .const import (
    CARD_MODE_EXTRA_JS,
    CARD_MODE_RESOURCE,
    CONF_BUDGET,
    CONF_CAPACITY,
    CONF_CARD_MODE,
    CONF_CHARGER,
    CONF_ENTITY,
    CONF_HOUR,
    CONF_NAME,
    CONF_POWER,
    CONF_POWER_W,
    CONF_SOC,
    CONF_TTL,
    DEFAULT_BUDGET,
    DOMAIN,
    ENERGY_UNITS,
    POWER_UNITS,
    SUBENTRY_CAR,
    SUBENTRY_CHARGER,
    SUBENTRY_LOAD,
)
from .easee import EASEE_DOMAIN, charger_id_of

EASEE_DEVICE = sel.DeviceSelector(
    sel.DeviceSelectorConfig(filter=sel.DeviceFilterSelectorConfig(integration=EASEE_DOMAIN))
)


def scan_pickers(hass: HomeAssistant) -> tuple[dict[str, Any], list[str]]:
    """Count what each picker offers and hides (Q4). Also return the kWh sensor list."""
    offered = wrong_unit = hidden = 0
    hidden_examples: list[str] = []
    hour_ids: list[str] = []
    hour_energy_class = 0
    for state in hass.states.async_all("sensor"):
        device_class = state.attributes.get("device_class")
        unit = state.attributes.get("unit_of_measurement")
        if device_class == "power":
            offered += 1
            wrong_unit += unit not in POWER_UNITS
        elif unit in POWER_UNITS:
            hidden += 1
            hidden_examples.append(state.entity_id)
        if unit in ENERGY_UNITS:
            hour_ids.append(state.entity_id)
            hour_energy_class += device_class == "energy"
    dev_reg = dr.async_get(hass)
    easee_devices = [
        f"{d.name_by_user or d.name} ({d.model}, charger_id={charger_id_of(d)})"
        for e in hass.config_entries.async_entries(EASEE_DOMAIN)
        for d in dr.async_entries_for_config_entry(dev_reg, e.entry_id)
    ]
    info = {
        "power": {
            "selector": "entity, filter domain=sensor device_class=power, unit checked on submit",
            "offered": offered,
            "offered_wrong_unit": wrong_unit,
            "right_unit_hidden": hidden,
            "right_unit_hidden_examples": hidden_examples[:10],
        },
        "hour": {
            "selector": "entity, domain=sensor, include_entities = every sensor in Wh/kWh",
            "offered": len(hour_ids),
            "with_device_class_energy": hour_energy_class,
        },
        "easee_devices": easee_devices,
    }
    return info, hour_ids


def soc_candidates(hass: HomeAssistant) -> list[str]:
    """Sensors that can be a car's state of charge: device class battery or unit %."""
    return sorted(
        s.entity_id
        for s in hass.states.async_all("sensor")
        if s.attributes.get("device_class") == "battery"
        or s.attributes.get("unit_of_measurement") == "%"
    )


def _unit_ok(hass: HomeAssistant, entity_id: str | None, units: dict[str, float]) -> bool:
    if not entity_id:
        return True
    state = hass.states.get(entity_id)
    return state is not None and state.attributes.get("unit_of_measurement") in units


def _is_easee_charger(hass: HomeAssistant, device_id: str | None) -> bool:
    if not device_id:
        return True
    return charger_id_of(dr.async_get(hass).async_get(device_id)) is not None


class HeadroomProbeConfigFlow(ConfigFlow, domain=DOMAIN):
    """Set up the probe from the UI. No YAML."""

    VERSION = 1

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Pick the meter sensors and one Easee charger."""
        errors: dict[str, str] = {}
        if user_input is not None:
            if not _unit_ok(self.hass, user_input[CONF_POWER], POWER_UNITS):
                errors[CONF_POWER] = "bad_power_unit"
            if not _unit_ok(self.hass, user_input.get(CONF_HOUR), ENERGY_UNITS):
                errors[CONF_HOUR] = "bad_energy_unit"
            if not _is_easee_charger(self.hass, user_input.get(CONF_CHARGER)):
                errors[CONF_CHARGER] = "not_easee"
            if not errors:
                await self.async_set_unique_id(DOMAIN)
                self._abort_if_unique_id_configured()
                return self.async_create_entry(title="Headroom probe", data=user_input)

        _, hour_ids = scan_pickers(self.hass)
        hour_cfg = sel.EntitySelectorConfig(domain="sensor")
        if hour_ids:
            hour_cfg["include_entities"] = hour_ids
        else:
            hour_cfg["device_class"] = "energy"
        schema = vol.Schema(
            {
                vol.Required(CONF_POWER): sel.EntitySelector(
                    sel.EntitySelectorConfig(
                        filter=sel.EntityFilterSelectorConfig(domain="sensor", device_class="power")
                    )
                ),
                vol.Optional(CONF_HOUR): sel.EntitySelector(hour_cfg),
                vol.Optional(CONF_CHARGER): EASEE_DEVICE,
            }
        )
        return self.async_show_form(
            step_id="user",
            data_schema=self.add_suggested_values_to_schema(schema, user_input or {}),
            errors=errors,
        )

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlow:
        """Return the options flow."""
        return HeadroomProbeOptionsFlow()

    @classmethod
    @callback
    def async_get_supported_subentry_types(
        cls, config_entry: ConfigEntry
    ) -> dict[str, type[ConfigSubentryFlow]]:
        """Chargers, cars and loads are subentries (Q5)."""
        return {
            SUBENTRY_CHARGER: ItemSubentryFlow,
            SUBENTRY_CAR: ItemSubentryFlow,
            SUBENTRY_LOAD: ItemSubentryFlow,
        }


class HeadroomProbeOptionsFlow(OptionsFlow):
    """Options. A change reloads the entry through the update listener."""

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Edit the options."""
        if user_input is not None:
            return self.async_create_entry(data=user_input)
        soc_cfg = sel.EntitySelectorConfig(domain="sensor", multiple=True)
        if candidates := soc_candidates(self.hass):
            soc_cfg["include_entities"] = candidates
        else:
            soc_cfg["device_class"] = "battery"
        schema = vol.Schema(
            {
                vol.Required(CONF_TTL, default=0): sel.NumberSelector(
                    sel.NumberSelectorConfig(min=0, max=60, step=1, mode=sel.NumberSelectorMode.BOX)
                ),
                vol.Required(CONF_BUDGET, default=DEFAULT_BUDGET): sel.NumberSelector(
                    sel.NumberSelectorConfig(min=0.5, max=50, step=0.5, unit_of_measurement="kWh")
                ),
                vol.Required(CONF_CARD_MODE, default=CARD_MODE_RESOURCE): sel.SelectSelector(
                    sel.SelectSelectorConfig(
                        options=[CARD_MODE_RESOURCE, CARD_MODE_EXTRA_JS],
                        translation_key=CONF_CARD_MODE,
                    )
                ),
                vol.Optional(CONF_SOC, default=[]): sel.EntitySelector(soc_cfg),
            }
        )
        return self.async_show_form(
            step_id="init",
            data_schema=self.add_suggested_values_to_schema(schema, self.config_entry.options),
        )


def _item_schema(kind: str) -> vol.Schema:
    fields: dict[Any, Any] = {vol.Required(CONF_NAME): sel.TextSelector()}
    if kind == SUBENTRY_CHARGER:
        fields[vol.Required(CONF_CHARGER)] = EASEE_DEVICE
    elif kind == SUBENTRY_CAR:
        fields[vol.Required(CONF_CAPACITY, default=60)] = sel.NumberSelector(
            sel.NumberSelectorConfig(min=1, max=200, unit_of_measurement="kWh")
        )
    else:
        fields[vol.Required(CONF_ENTITY)] = sel.EntitySelector(
            sel.EntitySelectorConfig(domain=["switch", "input_boolean", "climate", "water_heater"])
        )
        fields[vol.Required(CONF_POWER_W, default=1000)] = sel.NumberSelector(
            sel.NumberSelectorConfig(min=0, max=20000, step=50, unit_of_measurement="W")
        )
    return vol.Schema(fields)


class ItemSubentryFlow(ConfigSubentryFlow):
    """Add or reconfigure one charger, car or load. Deleting is built into the UI."""

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> SubentryFlowResult:
        """Add an item."""
        if user_input is not None:
            return self.async_create_entry(title=user_input[CONF_NAME], data=user_input)
        return self.async_show_form(step_id="user", data_schema=_item_schema(self._subentry_type))

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        """Change an item."""
        subentry = self._get_reconfigure_subentry()
        if user_input is not None:
            return self.async_update_and_abort(
                self._get_entry(), subentry, title=user_input[CONF_NAME], data=user_input
            )
        schema = self.add_suggested_values_to_schema(
            _item_schema(self._subentry_type), dict(subentry.data)
        )
        return self.async_show_form(step_id="reconfigure", data_schema=schema)
