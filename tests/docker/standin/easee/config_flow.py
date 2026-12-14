"""One stand-in charger per entry; the tests fill this form through the API."""

from __future__ import annotations

from typing import Any

import voluptuous as vol
from homeassistant.config_entries import ConfigFlow, ConfigFlowResult

SCHEMA = vol.Schema(
    {
        vol.Required("name"): str,
        vol.Required("serial"): str,
        vol.Required("circuit_id"): int,
        vol.Required("circuit_rating", default=20): vol.Coerce(float),
        vol.Required("phases", default=3): int,
        vol.Required("ttl_minute_s", default=60): vol.Coerce(float),
        vol.Required("initial_limit_a", default=20): int,
    }
)


class StandInFlow(ConfigFlow, domain="easee"):
    VERSION = 1

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        if user_input is None:
            return self.async_show_form(step_id="user", data_schema=SCHEMA)
        await self.async_set_unique_id(user_input["serial"])
        self._abort_if_unique_id_configured()
        return self.async_create_entry(title=user_input["name"], data=user_input)
