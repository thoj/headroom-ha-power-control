"""List every must requirement that has no test (docs/Testing.md, level 1, "Traceability").

A test proves a requirement by carrying its ID in its name, for example
``test_B7_three_peaks_on_different_days``. Requirements are read from docs/requirements.md
(``**B7 (must)**``) and the code rules from docs/Simulation.md (``**R1**``).

The build fails only for requirements in scope for the current implementation step, so
the list can be enforced as steps land. ``--all`` checks every must requirement.
"""

from __future__ import annotations

import argparse
import ast
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
MUST = re.compile(r"\*\*([A-Z]\d+) \(must\)\*\*")
RULE = re.compile(r"^- \*\*(R\d+)\*\*", re.MULTILINE)
ID = re.compile(r"^[A-Z]\d+$")
JS_TEST = re.compile(r"""^test\(["']([^"']+)["']""", re.MULTILINE)

# Requirements each implementation step must have tests for (docs/Implementation.md).
STEP_SCOPE: dict[int, set[str]] = {
    1: {
        "B1",
        "B2",
        "B3",
        "K1",
        "K2",
        "K3",
        "K4",
        "C3",
        "C5",
        "C11",
        "C12",
        "U1",
        "U2",
        "U3",
        "R1",
        "R2",
        "R3",
        "R4",
        "R5",
        "R6",
        "R7",
        "N5",
    },
    # Step 2 grows part by part (docs/Implementation.md): part 1 several chargers and cars,
    # part 2 loads and thermostats in one shed order, part 3 the dynamic budget, part 4
    # phase switching and the safety net, part 5 limits-only mode, overrides and the
    # master switch.
    2: {
        "O1",
        "O2",
        "O3",
        "O4",
        "O5",
        "O6",
        "O7",
        "O8",
        "O9",
        "O10",
        "C18",
        "K8",
        "C6",
        "C7",
        "C8",
        "C9",
        "C10",
        "U4",
        "U5",
        "U6",
        "U7",
        "U8",
        "U9",
        "U10",
        "B4",
        "B5",
        "B6",
        "B7",
        "B8",
        "B10",
        "L1",
        "L2",
        "L3",
        "L4",
        "L5",
        "L6",
        "L7",
        "L8",
        "L9",
        "T1",
        "T2",
        "T3",
        "T4",
        "T5",
        "T6",
        "T7",
        "T8",
        "T9",
        "T10",
        "T11",
        "K9",
        "C13",
        "C14",
        "C15",
        "C16",
        "C21",
        "S1",
        "S2",
        "S3",
        "S4",
        "S5",
        "S6",
        "S7",
        "S8",
        "S9",
        "S10",
        "S11",
    },
    # Step 3: the Home Assistant layer, tested inside Home Assistant (tests/homeassistant)
    # and the status card in Node (tests/card), with the charger types (G1 to G5).
    3: {
        "G1",
        "G2",
        "G3",
        "G4",
        "G5",
        "E1",
        "E2",
        "E3",
        "E4",
        "E5",
        "N2",
        "N3",
        "N4",
        "N8",
        "N9",
        "D1",
        "D2",
        "D3",
        "D4",
        "D5",
        "D6",
        "D7",
        "D8",
        "D11",
    },
}


def requirement_ids() -> list[str]:
    """Every must requirement and code rule, in document order."""
    requirements = (ROOT / "docs" / "requirements.md").read_text(encoding="utf-8")
    simulation = (ROOT / "docs" / "Simulation.md").read_text(encoding="utf-8")
    return MUST.findall(requirements) + RULE.findall(simulation)


def tested_ids(tests_dir: Path) -> dict[str, list[str]]:
    """Requirement ID to the names of the tests that carry it."""
    found: dict[str, list[str]] = {}
    for path in sorted(tests_dir.rglob("test_*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef) and node.name.startswith(
                "test_"
            ):
                for token in node.name.split("_")[1:]:
                    if ID.match(token):
                        found.setdefault(token, []).append(node.name)
    # The status card's tests (node:test): test("D3 D5 what it shows", ...).
    for path in sorted(tests_dir.rglob("*.test.mjs")):
        for name in JS_TEST.findall(path.read_text(encoding="utf-8")):
            for token in name.split():
                if not ID.match(token):
                    break
                found.setdefault(token, []).append(name)
    return found


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--step", type=int, default=max(STEP_SCOPE), help="implementation step")
    parser.add_argument("--all", action="store_true", help="fail on every untested must")
    parser.add_argument("-v", "--verbose", action="store_true", help="list tests per requirement")
    args = parser.parse_args(argv)

    ids = requirement_ids()
    tested = tested_ids(ROOT / "tests")
    scope = (
        set(ids)
        if args.all
        else set().union(*(s for step, s in STEP_SCOPE.items() if step <= args.step))
    )
    missing_in_scope = [i for i in ids if i in scope and i not in tested]
    missing_later = [i for i in ids if i not in scope and i not in tested]

    covered = [i for i in ids if i in tested]
    print(f"{len(covered)}/{len(ids)} must requirements have a test.")
    if args.verbose:
        for i in covered:
            print(f"  {i}: {', '.join(tested[i])}")
    if missing_later:
        print(f"Not yet in scope ({len(missing_later)}): {' '.join(missing_later)}")
    if missing_in_scope:
        print(f"MISSING for step {args.step}: {' '.join(missing_in_scope)}")
        return 1
    print(f"Every requirement in scope for step {args.step} has a test.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
