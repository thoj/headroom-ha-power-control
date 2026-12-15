"""Constants for the Headroom integration: config keys, subentry types and defaults.

No Home Assistant imports, so ``config.py`` and its tests run without Home Assistant.
"""

from __future__ import annotations

from typing import Final

DOMAIN: Final = "headroom"

# Subentry types (E2): each item is added, edited and removed on the integration's page.
SUBENTRY_CHARGER: Final = "charger"
SUBENTRY_CAR: Final = "car"
SUBENTRY_LOAD: Final = "load"
SUBENTRY_THERMOSTAT: Final = "thermostat"

# Global settings (requirements, global settings table). Entry data holds the meter
# entities; options hold everything a user may change later.
CONF_POWER: Final = "power_entity"
CONF_HOUR: Final = "hour_import_entity"
CONF_THRESHOLD: Final = "month_threshold_entity"
CONF_PEAKS: Final = "month_peak_entities"
CONF_BUDGET_MODE: Final = "budget_mode"
CONF_HOUR_BUDGET: Final = "hour_budget_kwh"
CONF_MARGIN: Final = "safety_margin_kwh"
CONF_TARIFF_STEPS: Final = "tariff_steps_kwh"
CONF_CEILING: Final = "ceiling_kwh"
CONF_NOTIFY: Final = "notify_target"
CONF_DRY_RUN: Final = "dry_run"  # N8
CONF_WINDOW_MIN: Final = "window_minutes"  # N9, in the collapsed advanced section
CONF_ADVANCED: Final = "advanced"  # The settings form section that holds the window
CONF_SHED_AFTER_PAUSE: Final = "shed_after_pause"  # K9
CONF_AT_RISK_FIRST: Final = "at_risk_first"  # S10
CONF_SAFETY_NET: Final = "safety_net"  # U10
CONF_OFFLINE_LIMIT: Final = "offline_limit_a"  # U7

BUDGET_STATIC: Final = "static"
BUDGET_DYNAMIC: Final = "dynamic"

# Per item.
CONF_NAME: Final = "name"
CONF_DEVICE: Final = "device_id"
CONF_STATUS: Final = "status_entity"
CONF_ITEM_POWER: Final = "power_entity"
CONF_PHASE_MODE: Final = "phase_mode"
CONF_VOLTAGE: Final = "voltage"
CONF_MIN_A: Final = "min_current_a"
CONF_MAX_A: Final = "max_current_a"
CONF_PRIORITY: Final = "priority"
CONF_CAR: Final = "car"
CONF_CONTROL_MODE: Final = "control_mode"
CONF_CAPACITY: Final = "capacity_kwh"
CONF_SOC: Final = "soc_entity"
CONF_ASSUMED_SOC: Final = "assumed_soc_pct"
CONF_TARGET: Final = "target_pct"
CONF_READY_BY: Final = "ready_by"
CONF_EFFICIENCY: Final = "efficiency_pct"
CONF_NOT_BEFORE: Final = "not_before"
CONF_ENTITY: Final = "entity_id"
CONF_RATED_W: Final = "rated_power_w"
CONF_SHED_ORDER: Final = "shed_order"
CONF_MIN_OFF: Final = "min_off_min"
CONF_MAX_OFF: Final = "max_off_min"
CONF_MIN_ON: Final = "min_on_min"
CONF_TURN_DOWN: Final = "turn_down_c"
CONF_SETBACK: Final = "setback_c"
CONF_LOWEST: Final = "lowest_room_c"
CONF_MAX_DOWN: Final = "max_down_min"
CONF_MIN_NORMAL: Final = "min_normal_min"

NO_CAR: Final = "none"

# Charger types (G1). A charger saved before types existed has no type: it is an Easee charger.
CONF_CHARGER_TYPE: Final = "charger_type"
CHARGER_EASEE: Final = "easee"
CHARGER_GENERIC: Final = "generic"
CHARGER_TYPES: Final = (CHARGER_EASEE, CHARGER_GENERIC)
# The generic type (G2, G3): a writable number sets the current; a switch, on while charging
# is allowed, pauses it. Whether a 0 A limit stops charging is read from the number's minimum.
CONF_LIMIT_ENTITY: Final = "limit_entity"
CONF_SWITCH_ENTITY: Final = "charge_switch_entity"
CONF_ZERO_STOPS: Final = "zero_stops"

# Option keys of the select fields; config.py maps them onto the core's enums.
PHASE_MODES: Final = ("three", "one", "switchable")
FIXED_PHASE_MODES: Final = ("three", "one")  # For a type with no circuit limit (G5)
CONTROL_MODES: Final = ("full", "limits_only")
VOLTAGES: Final = ("400", "230")  # TN first: the usual grid, and the default.

# Units accepted by the entity pickers (E3), with the factor to W or kWh.
POWER_UNITS: Final = {"W": 1.0, "kW": 1000.0}
ENERGY_UNITS: Final = {"Wh": 0.001, "kWh": 1.0}

DEFAULT_TARIFF_STEPS_TEXT: Final = "2, 5, 10, 15, 20, 25"
DEFAULT_WINDOW_MIN: Final = 60
