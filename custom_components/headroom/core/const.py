"""Constants for the control logic. Requirement IDs refer to docs/requirements.md."""

from __future__ import annotations

from datetime import timedelta

# B1, N9: the budget window. One constant, overridable per install (advanced setting).
DEFAULT_WINDOW = timedelta(hours=1)

# Control cycle: one step every 10 seconds, plus one on every meter update (K3).
CYCLE = timedelta(seconds=10)

# B3: safety margin subtracted from the budget before any comparison.
DEFAULT_SAFETY_MARGIN_KWH = 0.3

# M5: the meter counts as lost after this long without a new power value.
METER_TIMEOUT = timedelta(seconds=60)

# U2: minimum time between updates to one charger.
DEFAULT_MIN_UPDATE_INTERVAL = timedelta(seconds=30)

# U4: wait this long for the charger to report a sent limit before sending it again,
# and send again at most this many times.
READBACK_WAIT = timedelta(seconds=30)
MAX_RESENDS = 3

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
