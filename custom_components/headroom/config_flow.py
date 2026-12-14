"""Config flow for Headroom.

For now it only creates the single entry, so the empty integration can be installed and
loaded. Entity pickers for the meter, budget and chargers come in step 3.
"""

from __future__ import annotations

from typing import Any

from homeassistant.config_entries import ConfigFlow, ConfigFlowResult

from .const import DOMAIN


class HeadroomConfigFlow(ConfigFlow, domain=DOMAIN):
    """Handle the Headroom config flow."""

    VERSION = 1

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Create the entry once the user confirms."""
        if user_input is not None:
            return self.async_create_entry(title="Headroom", data={})
        return self.async_show_form(step_id="user")
