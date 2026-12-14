"""Real-charger probes (step 0, docs/Testing.md level 5). Not written yet.

Planned probes: time to live unit, fallback when the addon stops, charger limit expiry,
reboot and unplug, 6 A on 3 phases, phase change during a session, two chargers on one
circuit, read-back delay, update rate, Tibber and limits together.
"""

from __future__ import annotations

import sys

FORBIDDEN_SERVICES = frozenset({"set_charger_max_limit", "set_circuit_max_limit"})


def main() -> int:
    print("The charger probes are not written yet. See tools/probe/README.md.")
    return 1


if __name__ == "__main__":
    sys.exit(main())
