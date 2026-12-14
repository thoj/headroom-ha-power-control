"""Constants for the Headroom probe."""

from __future__ import annotations

from datetime import timedelta
from typing import Final

DOMAIN: Final = "headroom_probe"

CONF_POWER: Final = "power_entity"
CONF_HOUR: Final = "hour_energy_entity"
CONF_CHARGER: Final = "charger_device"
CONF_TTL: Final = "time_to_live"
CONF_BUDGET: Final = "hour_budget_kwh"
CONF_CARD_MODE: Final = "card_mode"
CONF_NAME: Final = "name"
CONF_ENTITY: Final = "entity"
CONF_POWER_W: Final = "power_w"
CONF_CAPACITY: Final = "capacity_kwh"

CARD_MODE_RESOURCE: Final = "resource"
CARD_MODE_EXTRA_JS: Final = "extra_js"

SUBENTRY_CHARGER: Final = "charger"
SUBENTRY_CAR: Final = "car"
SUBENTRY_LOAD: Final = "load"

DEFAULT_BUDGET: Final = 5.0
STEP_INTERVAL: Final = timedelta(seconds=10)
DIAG_EVERY_S: Final = 30.0
READBACK_WINDOW_S: Final = 180.0

POWER_UNITS: Final = {"W": 1.0, "kW": 1000.0}
ENERGY_UNITS: Final = {"Wh": 0.001, "kWh": 1.0}

STORAGE_VERSION: Final = 1

CARD_FILE: Final = "headroom-probe-card.js"
CARD_URL: Final = f"/{DOMAIN}/{CARD_FILE}"
CARD_VERSION: Final = "0.0.1"
EVENT_CARD_LOADED: Final = f"{DOMAIN}_card_loaded"
