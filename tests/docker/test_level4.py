"""Level 4: Headroom on a real, untouched Home Assistant in Docker (docs/Testing.md).

The tests run in file order and share one home (conftest.py): the removal test is last.
"""

from __future__ import annotations

import time
from datetime import UTC, datetime, timedelta

from .conftest import HOUSE_W, WALLBOX_LIMIT, WALLBOX_POWER, WALLBOX_SWITCH, Home
from .harness import Instance, wait_for
from .meter import POWER_ENTITY


def _reductions(home: Home, since: datetime, below: float) -> list[datetime]:
    """When the charger got a lower limit, or was paused, after ``since``."""
    found = []
    for call in home.calls():
        at = datetime.fromisoformat(call["at"])
        data = call["data"]
        if at >= since and (
            (call["service"] == "set_charger_dynamic_limit" and data["current"] < below)
            or (call["service"] == "action_command" and data["action_command"] == "pause")
        ):
            found.append(at)
    return found


def _below(value: float | None, limit: float, *, inclusive: bool = True) -> bool:
    """A reading at or below the limit. Not ``(value or 99)``: that turns 0 A into 99."""
    if value is None:
        return False
    return value <= limit if inclusive else value < limit


def _window_left_s(home: Home) -> float:
    state = home.ha.state("sensor.headroom_energy_this_hour")
    assert state is not None
    ends = state["attributes"]["hour_ends"]
    return (datetime.fromisoformat(ends) - datetime.now(UTC)).total_seconds()


def test_N5_headroom_loads_on_an_untouched_home_assistant(ha: Instance) -> None:
    assert ha.get("/api/config")["state"] == "RUNNING"
    assert [e["state"] for e in ha.entries("mqtt")] == ["loaded"]


def test_E1_E2_M1_set_up_through_the_api_with_the_meter_from_mqtt(home: Home) -> None:
    ha = home.ha
    (entry,) = ha.entries("headroom")
    assert entry["state"] == "loaded"
    meter = ha.state(POWER_ENTITY)
    assert meter is not None and meter["attributes"]["unit_of_measurement"] == "W"
    assert float(meter["state"]) >= HOUSE_W  # The real path: MQTT, entity, Headroom.
    status = wait_for(
        lambda: (
            (s := ha.state("sensor.headroom_status"))
            and s["state"] not in ("unknown", "unavailable")
            and s
        ),
        30,
        "Headroom's status",
    )
    assert status["state"] in ("normal", "limiting")
    # U7, C7: the setup actions reached the charger.
    services = {c["service"] for c in home.calls()}
    assert {
        "set_charger_phase_mode",
        "set_circuit_offline_limit",
        "set_circuit_dynamic_limit",
    } <= services
    # The charger is held at its 16 A maximum or below, never by a max limit action (C4).
    wait_for(
        lambda: _below(home.number("sensor.garage_dynamic_charger_limit"), 16), 30, "16 A or less"
    )
    assert not any("max_limit" in c["service"] for c in home.calls())
    # The card's car link: the charger's state names its car's device.
    charger_state = ha.state("sensor.garage_state")
    assert charger_state is not None and charger_state["attributes"]["car_device_id"]


def test_K3_U3_a_reduction_reaches_the_charger_within_15_seconds(home: Home) -> None:
    before = home.number("sensor.garage_dynamic_charger_limit")
    assert before is not None and before >= 10
    # 16 kW of house alone is over the 15 kW average, so the projection goes over the budget
    # at once, whatever the charger draws. Early in a window, since late in one the budget can
    # still have room left, and holding back is then right (B3).
    wait_for(lambda: _window_left_s(home) > 100, 130, "the start of a window")
    overloaded = home.reader.set_house(16000.0)
    lower = wait_for(lambda: _reductions(home, overloaded, before), 20, "a reduction", interval=0.2)
    took = (lower[0] - overloaded).total_seconds()
    assert took <= 15, f"the reduction took {took:.1f} s"
    log = home.ha.get(f"/api/diagnostics/config_entry/{home.entry_id}")["data"]["reason_log"]
    assert any(e["reason"].startswith(("Garage reduced", "Garage paused")) for e in log)  # N4


def test_N3_state_survives_a_real_restart(home: Home) -> None:
    ha = home.ha
    home.reader.set_house(HOUSE_W)
    ha.call("number", "set_value", {"entity_id": "number.headroom_hour_budget", "value": 0.6})
    wait_for(lambda: home.number("number.headroom_hour_budget") == 0.6, 10, "the new budget")
    diagnostics = f"/api/diagnostics/config_entry/{home.entry_id}"
    before = ha.get(diagnostics)["data"]
    ha.restart()
    wait_for(
        lambda: ha.entries("headroom")[0]["state"] == "loaded", 60, "Headroom after the restart"
    )
    assert home.number("number.headroom_hour_budget") == 0.6  # A setting entity's change.
    after = ha.get(diagnostics)["data"]
    totals = list(before["state"]["hourly_totals"])
    assert totals and all(t in after["state"]["hourly_totals"] for t in totals)  # The windows.
    assert after["setup_sent"] == before["setup_sent"]  # C7: the phase mode is not sent again.
    # Control resumes within one cycle: a new step runs within 10 s of Headroom loading.
    stepped = after["state"]["last_step_at"]
    wait_for(
        lambda: ha.get(diagnostics)["data"]["state"]["last_step_at"] != stepped, 12, "a new step"
    )
    ha.call("number", "set_value", {"entity_id": "number.headroom_hour_budget", "value": 0.5})


def test_the_dry_run_report_reads_a_real_home_assistant(home: Home) -> None:
    """tools/dryrun_report.py, step 5's comparison, against the real API and recorder."""
    from tools.dryrun_report import Client, fetch, report, rows

    ha = home.ha
    assert ha.token
    end = datetime.now(UTC) + timedelta(minutes=1)
    history = fetch(Client(ha.base, ha.token), end - timedelta(hours=2), end)
    assert history.meter and history.chargers["Garage"]  # From the recorder.
    table = rows(history)
    assert any(r.import_kwh for r in table)
    log = [e["reason"] for r in table for e in r.actions]
    assert any(reason.startswith(("Garage reduced", "Garage paused")) for reason in log)
    text = report(history)
    assert "Dry run is OFF." in text and "| Garage kWh |" in text


def test_G1_G2_a_generic_charger_is_added_and_its_number_lowered(home: Home) -> None:
    ha = home.ha
    home.reader.set_house(HOUSE_W)
    ha.call("input_number", "set_value", {"entity_id": WALLBOX_LIMIT, "value": 16})
    wait_for(lambda: (home.number(WALLBOX_POWER) or 0) > 10, 10, "the wallbox drawing 11 kW")
    menu = ha.subentry_flow(home.entry_id, "charger")
    result = ha.subentry_steps(
        menu,
        {"next_step_id": "generic"},
        {
            "name": "Wallbox",
            "limit_entity": WALLBOX_LIMIT,
            "power_entity": WALLBOX_POWER,
            "charge_switch_entity": WALLBOX_SWITCH,
            "phase_mode": "three",
            "voltage": "230",
            "min_current_a": 6,
            "max_current_a": 16,
            "priority": 2,
            "car": "none",
            "control_mode": "full",
        },
    )
    assert result["type"] == "create_entry", result
    wait_for(lambda: ha.entries("headroom")[0]["state"] == "loaded", 30, "Headroom to reload")
    # 16 kW of house alone is over the 15 kW average (as in the K3 test): the wallbox, last
    # in priority, has its number lowered or its switch turned off.
    wait_for(lambda: _window_left_s(home) > 100, 130, "the start of a window")
    home.reader.set_house(16000.0)
    wait_for(
        lambda: (
            _below(home.number(WALLBOX_LIMIT), 16, inclusive=False)
            or (ha.state(WALLBOX_SWITCH) or {}).get("state") == "off"
        ),
        20,
        "the wallbox lowered",
        interval=0.2,
    )
    data = ha.get(f"/api/diagnostics/config_entry/{home.entry_id}")["data"]
    assert data["chargers"]["Wallbox"]["type"] == "generic"
    assert data["chargers"]["Garage"]["type"] == "easee"
    assert not [c for c in home.calls() if "wallbox" in str(c["data"]).lower()]  # G5
    home.reader.set_house(HOUSE_W)


def test_U6_U7_the_circuit_falls_to_its_offline_limit_when_headroom_stops(home: Home) -> None:
    ha = home.ha
    wait_for(
        lambda: (
            (s := ha.state("sensor.garage_dynamic_circuit_limit")) and s["attributes"]["expires_at"]
        ),
        30,
        "a safety net with a time to live",
    )
    ha.session.delete(
        f"{ha.base}/api/config/config_entries/entry/{home.entry_id}", headers=ha._auth(), timeout=30
    ).raise_for_status()
    stopped = time.monotonic()
    circuit = wait_for(
        lambda: (
            (s := ha.state("sensor.garage_dynamic_circuit_limit"))
            and s["attributes"]["on_offline_limit"]
            and s
        ),
        45,
        "the time to live to run out",
    )
    assert time.monotonic() - stopped <= 35  # 15 minutes of 2 s, after the last renewal.
    assert circuit["attributes"]["currents"] == [6, 6, 6]  # U7: the chargers' minimum.
    wait_for(lambda: _below(home.number("sensor.garage_current"), 6), 15, "the charger at 6 A")


def test_N5_home_assistant_reports_nothing_deprecated_in_headroom(ha: Instance) -> None:
    """Home Assistant warns of calls it will remove; level 4 runs the newest releases."""
    lines = [
        line
        for line in ha.logs().splitlines()
        if "headroom" in line.lower() and "deprecat" in line.lower()
    ]
    assert lines == []
