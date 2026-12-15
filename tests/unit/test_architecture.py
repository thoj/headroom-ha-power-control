"""Code rules that make simulation possible (docs/Simulation.md, R1 to R3)."""

from __future__ import annotations

import ast
from pathlib import Path

CORE = Path(__file__).resolve().parents[2] / "custom_components" / "headroom" / "core"
STDLIB_ALLOWED = {
    "__future__",
    "collections",
    "copy",
    "itertools",
    "dataclasses",
    "datetime",
    "enum",
    "functools",
    "math",
    "typing",
}


def _imports(path: Path) -> list[tuple[str, int]]:
    """(module, level) for every import in a file."""
    found = []
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            found += [(alias.name, 0) for alias in node.names]
        elif isinstance(node, ast.ImportFrom):
            found.append((node.module or "", node.level))
    return found


def test_R1_core_has_no_homeassistant_imports() -> None:
    files = sorted(CORE.glob("*.py"))
    assert files
    for path in files:
        for module, level in _imports(path):
            assert not module.startswith("homeassistant"), f"{path.name} imports {module}"
            if level == 0:
                assert module.split(".")[0] in STDLIB_ALLOWED, f"{path.name} imports {module}"


def test_R3_R6_core_reads_no_clock_and_uses_no_randomness() -> None:
    for path in CORE.glob("*.py"):
        text = path.read_text(encoding="utf-8")
        for banned in (
            "datetime.now",
            ".now()",
            "utcnow",
            "time.time",
            "import random",
            "monotonic",
        ):
            assert banned not in text, f"{path.name} uses {banned}"


def test_N5_integration_package_imports_without_home_assistant() -> None:
    import custom_components.headroom as integration

    assert integration.async_setup_entry is not None


CHARGERS = CORE.parent / "chargers"
PURE_CHARGER_MODULES = ("__init__.py", "calls.py", "easee_actions.py", "generic_actions.py")


def test_R2_the_core_meets_the_world_only_through_readings_and_commands() -> None:
    """Each charger type's actions module is pure, so the simulator sends the same calls (G1)."""
    from dataclasses import fields

    from custom_components.headroom.chargers.easee_actions import EaseeActions
    from custom_components.headroom.chargers.generic_actions import GenericActions
    from custom_components.headroom.core import ChargerTraits, Readings, step

    assert list(step.__annotations__) == ["config", "state", "readings", "return"]
    assert {f.name for f in fields(Readings)} >= {"meter", "chargers", "loads", "thermostats"}
    for path in (CHARGERS / name for name in PURE_CHARGER_MODULES):
        for module, _level in _imports(path):
            assert not module.startswith("homeassistant"), f"{path.name} imports {module}"
    for actions in (EaseeActions("EH1"), GenericActions("number.limit", None, ChargerTraits())):
        assert isinstance(actions.traits, ChargerTraits) and callable(actions.call)
