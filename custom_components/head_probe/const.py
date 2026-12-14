"""Constants for the Headroom probe."""

from __future__ import annotations

from datetime import timedelta
from typing import Final

DOMAIN: Final = "head_probe"

CONF_POWER: Final = "power_entity"
CONF_HOUR: Final = "hour_energy_entity"
CONF_CHARGER: Final = "charger_device"
CONF_TTL: Final = "time_to_live"
CONF_BUDGET: Final = "hour_budget_kwh"
CONF_CARD_MODE: Final = "card_mode"
CONF_SOC: Final = "car_soc_entities"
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

# Two-car session: timeline of charger and meter states.
# Meter power writes about every 10 s (8,640 a day). Easee entities change far less often
# once attribute-only changes are dropped, even with the bursts seen on the real home, so
# 60,000 samples hold well over 24 h. Saved 5 minutes after the first unsaved sample.
TIMELINE_CAP: Final = 60_000
TIMELINE_SAVE_DELAY_S: Final = 300
TIMELINE_ROLES: Final = (
    "status",
    "power",
    "current",
    "output_limit",
    "dynamic_limit",
    "reason_no_current",
    "phase_mode",
    "online",
    "session_energy",
    "lifetime_energy",
)
# Roles whose updates (changes and same-value writes) are timed while charging and otherwise.
FRESHNESS_ROLES: Final = ("power", "current", "session_energy")
GAPS_KEPT: Final = 500  # intervals kept per entity and bucket, for the 90th percentile
BURST_WINDOW_S: Final = 10.0  # changes to unavailable this close together form one burst
MAX_GAP_S: Final = 900.0  # longer gaps between samples are not counted in the circuit summary
CIRCUIT_RATED_DEFAULT_A: Final = 20.0

# Circuit split test (manual only).
SPLIT_MIN_A: Final = 6.0
SPLIT_BOTH_A: Final = 10.0
SPLIT_HOLD_S: Final = 180.0
SPLIT_POLL_S: Final = 5.0
SPLIT_UNUSABLE_ABORT_S: Final = 60.0
# A car may stop for a few seconds and start again by itself (Høyre's did, probe 0.0.6):
# the split test aborts only when one has not charged for this long.
SPLIT_STOP_ABORT_S: Final = 60.0

# Pause/resume test (manual only).
PAUSE_WATCH_S: Final = 90.0
RESUME_WATCH_S: Final = 120.0
POWER_ZERO_KW: Final = 0.1  # power at or below this counts as stopped
POWER_BACK_KW: Final = 0.5  # power above this after resume counts as charging again

# Phase switch test (manual only): circuit dynamic limit to one phase, then back.
PHASE_BASELINE_S: Final = 30.0
PHASE_SWITCH_WATCH_S: Final = 180.0
PHASE_RESTORE_WATCH_S: Final = 120.0
PHASE_POLL_S: Final = 2.0
PHASE_SWITCH_TTL_MIN: Final = 5  # minutes (easee_hass services.yaml); expires by itself
PHASE_RESTORE_TTL_MIN: Final = 0  # no expiry: never falls back to the offline limit
PHASE_CALL_TIMEOUT_S: Final = 20.0  # two tries fit in the 60 s wait at stop
PHASE_VOLTS: Final = 230.0
PHASE_MIN_CURRENT_A: Final = 1.0  # below this the phase estimate is left empty
PHASE_STOPPED_W: Final = 100.0  # charger power at or below this counts as stopped
PHASE_CHARGING_W: Final = 500.0  # charger power above this counts as charging

# 0 A limit test (manual only): charger dynamic limit to 0 A, then back to the limit it had.
ZERO_BASELINE_S: Final = 30.0
ZERO_WATCH_S: Final = 120.0
ZERO_RESTORE_WATCH_S: Final = 180.0
ZERO_POLL_S: Final = 2.0
ZERO_CALL_TIMEOUT_S: Final = 20.0  # two tries and the 5 s pause fit in the 60 s wait at stop

# Resume order test (manual only): pause, resume, and a charger dynamic limit X sent right after
# the resume call returns. Does X survive, or does the 32 A Easee sets on resume win?
RESUME_ORDER_BASELINE_S: Final = 20.0
RESUME_ORDER_PAUSE_WATCH_S: Final = 45.0
RESUME_ORDER_WATCH_S: Final = 90.0
RESUME_ORDER_POLL_S: Final = 1.0
RESUME_ORDER_SETTLE_S: Final = 10.0  # restore: wait this long at most for resume to show
# Restore worst case: 2 resumes and 2 limits of 10 s, two 5 s pauses and the 10 s settle = 60 s,
# within the 75 s wait at stop.
RESUME_ORDER_CALL_TIMEOUT_S: Final = 10.0
RESUME_ORDER_STOP_WAIT_S: Final = 75.0
RESUME_ORDER_X_A: Final = 8
RESUME_ORDER_X_ALT_A: Final = 7  # used when the limit before the test is 8 A
EASEE_RESUME_A: Final = 32  # the charger dynamic limit Easee set on resume on the real home

# Plug-in limits summary (passive): dynamic limit changes in the first minutes after plug-in.
PLUGIN_WINDOW_S: Final = 300.0
PLUGINS_KEPT: Final = 10  # per charger
PROBE_SEND_TAIL_S: Final = 30.0  # a change this long after a probe send still counts as probe
# Limit changes by others: a change this soon after a probe call counts as the probe's (the
# reported limit follows a call within about 6 s on the real home), and how many are kept.
PROBE_CALL_TAIL_S: Final = 15.0
FOREIGN_KEPT: Final = 200  # per charger

CARD_FILE: Final = "headroom-probe-card.js"
CARD_URL: Final = f"/{DOMAIN}/{CARD_FILE}"
CARD_VERSION: Final = "0.0.3"
EVENT_CARD_LOADED: Final = f"{DOMAIN}_card_loaded"
