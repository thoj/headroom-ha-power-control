"""Constants for the control logic. Requirement IDs refer to docs/requirements.md."""

from __future__ import annotations

from datetime import time, timedelta

# B1, N9: the budget window. One constant, overridable per install (advanced setting).
DEFAULT_WINDOW = timedelta(hours=1)

# Control cycle: one step every 10 seconds, plus one on every meter update (K3).
CYCLE = timedelta(seconds=10)

# B3: safety margin subtracted from the budget before any comparison.
DEFAULT_SAFETY_MARGIN_KWH = 0.3
# B4: upper limits of the grid company's tariff steps, in kWh per hour.
DEFAULT_TARIFF_STEPS_KWH = (2.0, 5.0, 10.0, 15.0, 20.0, 25.0)

# M5: the meter counts as lost after this long without a new power value.
# M5: raised from 60 s on 2026-12-16, when the real home's reader link dropped out for 60 to
# 90 s several times a night and each time sent the chargers to their minimum.
METER_TIMEOUT = timedelta(seconds=120)

# U2: minimum time between updates to one charger.
DEFAULT_MIN_UPDATE_INTERVAL = timedelta(seconds=30)

# U4: wait this long for the charger to report a sent limit before sending it again,
# and send again at most this many times.
READBACK_WAIT = timedelta(seconds=30)
MAX_RESENDS = 3

# O11: this many changes to a charger limit by someone else within the period tell the user.
FOREIGN_CHANGES = 3
FOREIGN_CHANGE_PERIOD = timedelta(hours=1)
# O12: a change this soon after the addon's own command to the value it explains is its own,
# and how many changes by others are kept per charger.
OWN_CHANGE_WINDOW = timedelta(seconds=30)
LIMIT_LOG_KEPT = 50

# Phase switching (C8 to C10).
PHASE_UP_HOLD = timedelta(minutes=5)  # C9: room for the 3 phase minimum this long first.
PHASE_CHANGE_GAP = timedelta(minutes=10)  # C10: at most one phase change this often.
# Below this ratio of power to (current x 230 V) a charger runs on 1 phase: 3 phases give
# 1.73 on a 230 V IT grid and 3.0 on a 400 V TN grid.
ONE_PHASE_RATIO = 1.4
PHASE_SEEN_MIN_W = 500.0  # Too little power to tell the phases apart below this.

# Safety net (U6, U7): the circuit dynamic limit with a time to live, renewed in time.
DEFAULT_CIRCUIT_TTL = timedelta(minutes=15)
# Renewed this long before it runs out, or a third of the time to live if that is shorter,
# so a short time to live is not renewed at every step.
TTL_RENEW_BEFORE = timedelta(minutes=5)

# K4: an increase needs room that has lasted this long.
INCREASE_HOLD = timedelta(seconds=60)

# K5: no charger current is raised in the last minutes of a window.
NO_RAISE_TAIL = timedelta(minutes=5)

# C17: a paused charger stays paused for at least this long.
MIN_PAUSE = timedelta(minutes=5)

# C12: charger current limits in whole amperes.
MIN_CURRENT_A = 6
MAX_CURRENT_A = 32
DEFAULT_MAX_CURRENT_A = 16

# C11: watts per ampere. One phase is always phase to neutral at 230 V.
WATTS_PER_AMP_1_PHASE = 230.0
WATTS_PER_AMP_3_PHASE_230V = 398.0  # sqrt(3) * 230 V, IT network
WATTS_PER_AMP_3_PHASE_400V = 693.0  # sqrt(3) * 400 V, TN network

# Stored hourly totals kept in the state object (about two months of hours).
MAX_HOURLY_TOTALS = 24 * 62

# C16: a car drawing less than offered is counted at its real draw after this long.
UNDER_DRAW_AFTER = timedelta(minutes=2)
# C16: a car counts as drawing less than offered when it draws this much below its limit.
UNDER_DRAW_TOLERANCE_A = 1.0
# C16: below this, a charger with a car connected counts as not drawing at all.
NOT_DRAWING_W = 100.0

# S2: a state of charge entity counts as fresh for this long after its last update.
SOC_FRESH = timedelta(hours=6)
# S3: assumed state of charge at plug-in, target charge, ready-by time, efficiency.
DEFAULT_ASSUMED_SOC_PCT = 40.0
DEFAULT_TARGET_SOC_PCT = 80.0
DEFAULT_READY_BY = time(7, 0)
DEFAULT_EFFICIENCY = 0.9
# S9: how often deadline status is worked out.
DEADLINE_CHECK = timedelta(minutes=1)
# S9: an at-risk car is back on track once the minimum current would deliver this much
# more than it needs. Keeps the status from flapping around the line.
ON_TRACK_MARGIN = 1.1
# S9: once a car's real charge reached its target this session, it counts as at target until it
# falls this many percentage points below. Preheating or standby took the real home's Tesla
# from 80 % to 79 % before it left, and it was reported as missing its target.
TARGET_HYSTERESIS_PCT = 3.0

# L4, L5: sheddable load defaults.
DEFAULT_LOAD_MIN_OFF = timedelta(minutes=5)
DEFAULT_LOAD_MAX_OFF = timedelta(minutes=60)
DEFAULT_LOAD_MIN_ON = timedelta(minutes=15)
# L2, T4: a load or heater with a power entity counts as drawing above this.
DRAWING_W = 50.0

# T2, T7, T8: thermostat defaults.
DEFAULT_TURN_DOWN_C = 3.0
DEFAULT_LOWEST_ROOM_C = 16.0
DEFAULT_MAX_DOWN = timedelta(minutes=60)
DEFAULT_MIN_NORMAL = timedelta(minutes=15)

# M2: no home imports this much in an hour, so a larger hour counter is some other total, such
# as the meter's lifetime import. The setup refuses it, and the control step never trusts it.
MAX_HOUR_IMPORT_KWH = 100.0
