"""Level 4 fixtures: one throwaway home for the whole run (docs/Testing.md).

Run with ``pytest tests/docker``; ``--ha-version`` picks the image (``beta``, for example).
Needs Docker. The instance is removed at the end, and its log is printed when a test fails.

The home: Home Assistant with MQTT, a stand-in amsleser.no reader publishing the meter, one
stand-in Easee charger on a 20 A circuit with a car plugged in, and Headroom set up through
its config flows with a 2 minute window (N9) and a 0.5 kWh budget, so 15 kW on average. A
generic charger made of helpers (configuration.yaml) is added by its own test.
"""

from __future__ import annotations

import shutil
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any

import pytest

from .harness import Instance, wait_for
from .meter import POWER_ENTITY, AmsReader

SERIAL = "EH000001"
CHARGER = "Garage"
WALLBOX_LIMIT = "input_number.wallbox_limit"
WALLBOX_SWITCH = "input_boolean.wallbox_charging"
WALLBOX_POWER = "sensor.wallbox_power"
CAR = "Test car"
WINDOW_MIN = 2
TTL_MINUTE_S = WINDOW_MIN * 60 / 60  # N9: a minute of time to live lasts window / 60.
BUDGET_KWH = 0.5  # Per 2 minute window: 15 kW on average.
HOUSE_W = 6000.0  # With the charger at 16 A (6.4 kW) the home stays well under 15 kW.


def pytest_addoption(parser: pytest.Parser) -> None:
    parser.addoption("--ha-version", default=None, help="Home Assistant image tag")


@dataclass
class Home:
    ha: Instance
    reader: AmsReader
    entry_id: str

    def calls(self) -> list[dict[str, Any]]:
        """Every action the stand-in charger received, oldest first."""
        result = self.ha.post(
            "/api/services/easee/test_calls?return_response", {"charger_id": SERIAL}
        )
        calls: list[dict[str, Any]] = result["service_response"]["calls"]
        return calls

    def number(self, entity_id: str) -> float | None:
        state = self.ha.state(entity_id)
        try:
            return float(state["state"]) if state else None
        except ValueError:
            return None

    def charger_w(self) -> float:
        """Both chargers, as the meter sees them."""
        kws = (self.number("sensor.garage_power"), self.number(WALLBOX_POWER))
        return sum(kw * 1000 for kw in kws if kw is not None)


def settings(**extra: Any) -> dict[str, Any]:
    return {
        "power_entity": POWER_ENTITY,
        "budget_mode": "static",
        "hour_budget_kwh": BUDGET_KWH,
        "safety_margin_kwh": 0.0,
    } | extra


def setup_headroom(ha: Instance) -> str:
    """Headroom through its flows, as a person would: settings, the window, a car, the charger.

    The car is linked to the charger so the card's car link runs too: its device lookup was a
    deprecated call that only the real home showed.
    """
    result = ha.flow("headroom", settings())
    assert result["type"] == "create_entry", result
    entry_id = result["result"]["entry_id"]
    ha.options_flow(entry_id, settings(advanced={"window_minutes": WINDOW_MIN}))
    wait_for(lambda: ha.entries("headroom")[0]["state"] == "loaded", 30, "Headroom to reload")
    result = ha.subentry_flow(entry_id, "car", {"name": CAR, "capacity_kwh": 60})
    assert result["type"] == "create_entry", result
    wait_for(lambda: ha.entries("headroom")[0]["state"] == "loaded", 30, "Headroom to reload")
    device_id = template(ha, "{{ device_id('sensor.garage_status') }}")
    menu = ha.subentry_flow(entry_id, "charger")  # G1: the type first.
    assert menu["type"] == "menu" and menu["menu_options"] == ["easee", "generic"], menu
    form = ha.subentry_steps(menu, {"next_step_id": "easee"})  # It lists the cars.
    car_id = _option(form, "car", CAR)
    result = ha.subentry_steps(
        form,
        {
            "name": CHARGER,
            "device_id": device_id,
            "phase_mode": "three",
            "voltage": "230",
            "min_current_a": 6,
            "max_current_a": 16,
            "priority": 1,
            "car": car_id,
            "control_mode": "full",
        },
        {"status_entity": "sensor.garage_status", "power_entity": "sensor.garage_power"},
    )
    assert result["type"] == "create_entry", result
    wait_for(lambda: ha.entries("headroom")[0]["state"] == "loaded", 30, "Headroom to reload")
    return entry_id


def _option(form: dict[str, Any], field: str, label: str) -> str:
    """The value of the select option shown as ``label`` in a form's field."""
    (schema,) = (f for f in form["data_schema"] if f["name"] == field)
    options = schema["selector"]["select"]["options"]
    return str(next(o["value"] for o in options if o["label"] == label))


def template(ha: Instance, text: str) -> str:
    response = ha.session.post(
        f"{ha.base}/api/template", headers=ha._auth(), json={"template": text}, timeout=10
    )
    response.raise_for_status()
    return response.text


@pytest.fixture(scope="session")
def ha(request: pytest.FixtureRequest) -> Iterator[Instance]:
    if shutil.which("docker") is None:
        pytest.skip("level 4 needs Docker")
    instance = Instance(ha_version=request.config.getoption("--ha-version"))
    try:
        instance.start()
        instance.onboard()
        instance.wait_ready(120)
        instance.setup_mqtt()
        yield instance
    finally:
        if request.session.testsfailed:
            print(instance.logs()[-30000:])
        instance.stop()


@pytest.fixture(scope="session")
def home(ha: Instance) -> Iterator[Home]:
    ha.flow(
        "easee",
        {
            "name": CHARGER,
            "serial": SERIAL,
            "circuit_id": 522981,
            "circuit_rating": 20,
            "phases": 3,
            "ttl_minute_s": TTL_MINUTE_S,
            "initial_limit_a": 20,
        },
    )
    state: dict[str, Home] = {}
    reader = AmsReader(
        "127.0.0.1",
        ha.mqtt_port,
        charger_w=lambda: state["home"].charger_w() if "home" in state else 0.0,
        house_w=HOUSE_W,
    )
    reader.announce()
    reader.start()
    try:
        wait_for(
            lambda: (
                ha.state(POWER_ENTITY)
                and ha.state(POWER_ENTITY)["state"] not in ("unknown", "unavailable")
            ),
            30,
            "the meter entity",
        )
        ha.call("easee", "test_plug_in", {"charger_id": SERIAL, "soc_pct": 30, "capacity_kwh": 75})
        state["home"] = Home(ha, reader, setup_headroom(ha))
        yield state["home"]
    finally:
        reader.stop()
