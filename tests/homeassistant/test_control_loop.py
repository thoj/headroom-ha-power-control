"""Level 3: the control loop inside Home Assistant (actions, time, bad input, restart, dry run)."""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

from freezegun.api import FrozenDateTimeFactory
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
)

from .conftest import EASEE_SERVICES, add_easee_charger, charger_data, headroom_entry, subentry

Calls = list[tuple[str, dict[str, Any]]]
FORBIDDEN = {"set_charger_max_limit", "set_circuit_max_limit"}


def _at(hour: int, minute: int, second: int = 0) -> datetime:
    return datetime(2026, 1, 15, hour, minute, second, tzinfo=dt_util.get_default_time_zone())


async def _load(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED


def _limits(calls: Calls) -> list[int]:
    return [d["current"] for s, d in calls if s == "set_charger_dynamic_limit"]


async def _garage(
    hass: HomeAssistant,
    meter: dict[str, str],
    freezer: FrozenDateTimeFactory,
    **options: Any,
) -> MockConfigEntry:
    """17:30, 12 kW import, the garage charging at 16 A (6.4 kW on 3 x 230 V) under 5 kWh.

    Allowed is 4.7 kWh over the 30 minutes left, 9.4 kW; the house takes 5.6 kW, which
    leaves 3.8 kW, 9 A, for the charger.
    """
    freezer.move_to(_at(17, 30))
    hass.states.async_set("sensor.ams_p", "12000", {"unit_of_measurement": "W"})
    device_id = add_easee_charger(hass, "Garage", "EH000001", power_kw=6.4, limit_a=16)
    entry = headroom_entry(
        hass, meter, [subentry("charger", "Garage", charger_data(device_id))], **options
    )
    await _load(hass, entry)
    return entry


async def test_K1_U3_over_budget_the_charger_is_reduced_at_once(
    hass: HomeAssistant, meter: dict[str, str], easee_calls: Calls, freezer: FrozenDateTimeFactory
) -> None:
    entry = await _garage(hass, meter, freezer)
    limits = _limits(easee_calls)
    assert limits == [9]
    _service, data = next(c for c in easee_calls if c[0] == "set_charger_dynamic_limit")
    assert data == {"charger_id": "EH000001", "current": limits[0]}  # C3, U5: no time to live
    runtime = entry.runtime_data
    assert runtime.status is not None and runtime.status.projected_kwh > 4.7
    entry_log = runtime.sender.log[-1]
    assert entry_log.sent and "Garage" in entry_log.reason  # N4: logged with its reason


async def test_C4_the_maximum_limit_actions_are_never_called(
    hass: HomeAssistant, meter: dict[str, str], easee_calls: Calls, freezer: FrozenDateTimeFactory
) -> None:
    await _garage(hass, meter, freezer)
    for minute in range(1, 40):
        hass.states.async_set(
            "sensor.ams_p", str(2000 + 300 * (minute % 20)), {"unit_of_measurement": "W"}
        )
        freezer.tick(timedelta(seconds=10))
        async_fire_time_changed(hass)
        await hass.async_block_till_done()
    assert easee_calls
    assert not {s for s, _ in easee_calls} & FORBIDDEN
    assert {s for s, _ in easee_calls} <= set(EASEE_SERVICES) - FORBIDDEN


async def test_K3_N2_a_meter_change_steps_at_once_without_waiting_for_the_timer(
    hass: HomeAssistant, meter: dict[str, str], easee_calls: Calls, freezer: FrozenDateTimeFactory
) -> None:
    freezer.move_to(_at(17, 30))
    hass.states.async_set("sensor.ams_p", "3000", {"unit_of_measurement": "W"})
    device_id = add_easee_charger(hass, "Garage", "EH000001", power_kw=2.4, limit_a=6)
    entry = headroom_entry(hass, meter, [subentry("charger", "Garage", charger_data(device_id))])
    await _load(hass, entry)
    before = len(_limits(easee_calls))
    freezer.tick(timedelta(seconds=3))
    hass.states.async_set("sensor.ams_p", "14000", {"unit_of_measurement": "W"})  # oven on
    await hass.async_block_till_done()
    assert entry.runtime_data.status.projected_kwh > 4.7
    after = easee_calls[before:]
    assert any(s in ("action_command", "set_charger_dynamic_limit") for s, _ in after)


async def test_K6_an_unavailable_meter_is_safe_mode_not_an_error(
    hass: HomeAssistant, meter: dict[str, str], easee_calls: Calls, freezer: FrozenDateTimeFactory
) -> None:
    entry = await _garage(hass, meter, freezer)
    hass.states.async_set("sensor.ams_p", "unavailable")
    for _ in range(14):  # past the 120 s meter timeout
        freezer.tick(timedelta(seconds=10))
        async_fire_time_changed(hass)
        await hass.async_block_till_done()
    assert entry.runtime_data.status.safe_mode
    assert _limits(easee_calls)[-1] == 6  # K6: the fallback is the minimum


async def _restart_without_meter(
    hass: HomeAssistant, meter: dict[str, str], freezer: FrozenDateTimeFactory
) -> MockConfigEntry:
    """Home Assistant starts and Headroom loads before the meter reader has reported."""
    freezer.move_to(_at(17, 30))
    hass.states.async_set("sensor.ams_p", "unavailable")
    device_id = add_easee_charger(hass, "Garage", "EH000001", power_kw=6.4, limit_a=16)
    entry = headroom_entry(hass, meter, [subentry("charger", "Garage", charger_data(device_id))])
    await _load(hass, entry)
    return entry


async def _ticks(hass: HomeAssistant, freezer: FrozenDateTimeFactory, count: int) -> None:
    for _ in range(count):
        freezer.tick(timedelta(seconds=10))
        async_fire_time_changed(hass)
        await hass.async_block_till_done()


async def test_K6_after_a_start_the_meter_is_waited_for_not_lost(
    hass: HomeAssistant, meter: dict[str, str], easee_calls: Calls, freezer: FrozenDateTimeFactory
) -> None:
    """The real home, 21:43 on 2026-12-17: after a restart Headroom stepped before the reader
    was back, went into safe mode at once, and cut Venstre from 14 A to 6 A for a minute."""
    entry = await _restart_without_meter(hass, meter, freezer)
    await _ticks(hass, freezer, 3)
    assert entry.runtime_data.status is None  # Nothing decided yet ...
    assert _limits(easee_calls) == []  # ... and the charger keeps its 16 A.
    hass.states.async_set("sensor.ams_p", "12000", {"unit_of_measurement": "W"})
    await hass.async_block_till_done()
    status = entry.runtime_data.status
    assert status is not None and not status.safe_mode
    assert _limits(easee_calls) == [9]  # Controlled as usual, as soon as the meter is back.


async def test_K6_a_meter_that_never_comes_after_a_start_is_lost_after_the_timeout(
    hass: HomeAssistant, meter: dict[str, str], easee_calls: Calls, freezer: FrozenDateTimeFactory
) -> None:
    entry = await _restart_without_meter(hass, meter, freezer)
    await _ticks(hass, freezer, 11)  # 110 s
    assert entry.runtime_data.status is None
    await _ticks(hass, freezer, 2)  # past 120 s
    assert entry.runtime_data.status.safe_mode
    assert _limits(easee_calls) == [6]
    assert any("meter lost" in e.reason for e in entry.runtime_data.sender.log)


async def test_K7_an_unknown_charger_state_is_skipped_not_an_error(
    hass: HomeAssistant, meter: dict[str, str], easee_calls: Calls, freezer: FrozenDateTimeFactory
) -> None:
    entry = await _garage(hass, meter, freezer)
    hass.states.async_set("sensor.garage_status", "unknown")
    hass.states.async_set("sensor.garage_power", "unavailable")
    count = len(easee_calls)
    freezer.tick(timedelta(seconds=10))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED
    assert len(easee_calls) == count  # nothing sent to a charger that does not answer


async def test_N8_dry_run_calls_no_action(
    hass: HomeAssistant, meter: dict[str, str], easee_calls: Calls, freezer: FrozenDateTimeFactory
) -> None:
    entry = await _garage(hass, meter, freezer, dry_run=True)
    assert easee_calls == []
    log = list(entry.runtime_data.sender.log)
    assert log and all(not e.sent and e.error == "dry run" for e in log)
    assert any(e.action == "easee.set_charger_dynamic_limit" for e in log)


async def test_N8_dry_run_logs_each_action_once_and_sees_no_other_service(
    hass: HomeAssistant, meter: dict[str, str], easee_calls: Calls, freezer: FrozenDateTimeFactory
) -> None:
    """The real home, 2026-12-15: the charger kept its own limit, as nothing was sent, so dry
    run logged the same reduction every 30 s, reported another service, and logged the setup
    actions again at every reload."""
    entry = await _garage(hass, meter, freezer, dry_run=True)
    for _ in range(18):  # Three minutes; the charger still reports its own 16 A.
        freezer.tick(timedelta(seconds=10))
        async_fire_time_changed(hass)
        await hass.async_block_till_done()
    log = list(entry.runtime_data.sender.log)
    limits = [e.reason for e in log if e.action == "easee.set_charger_dynamic_limit"]
    assert len(limits) == len(set(limits)) >= 1
    assert not any(e.action.startswith("notify") for e in log)
    setup = [e for e in log if e.action == "easee.set_charger_phase_mode"]
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    again = [e for e in entry.runtime_data.sender.log if e.action == "easee.set_charger_phase_mode"]
    assert len(setup) == 1 and again == []
    assert easee_calls == []


async def test_N3_the_state_comes_back_after_a_reload_and_control_resumes(
    hass: HomeAssistant, meter: dict[str, str], easee_calls: Calls, freezer: FrozenDateTimeFactory
) -> None:
    entry = await _garage(hass, meter, freezer)
    sid = next(iter(entry.subentries))
    sent = entry.runtime_data.state.chargers[sid].last_sent_a
    assert sent is not None
    window = entry.runtime_data.state.window_start
    await entry.runtime_data.async_set_charge_now(sid, True)
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    state = entry.runtime_data.state
    assert state.window_start == window
    assert state.chargers[sid].charge_now is True  # overrides survive (N3)
    assert state.chargers[sid].last_sent_a is not None
    assert entry.runtime_data.status is not None  # stepped at once after loading


async def test_N3_the_state_is_written_on_unload_and_read_on_the_next_start(
    hass: HomeAssistant,
    meter: dict[str, str],
    easee_calls: Calls,
    freezer: FrozenDateTimeFactory,
    hass_storage: dict[str, Any],
) -> None:
    entry = await _garage(hass, meter, freezer)
    before = entry.runtime_data.state.to_dict()
    await hass.config_entries.async_unload(entry.entry_id)
    stored = hass_storage[f"headroom.{entry.entry_id}"]["data"]
    assert stored["state"]["window_start"] == before["window_start"]
    assert stored["setup_sent"]
    freezer.tick(timedelta(seconds=30))
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    sid = next(iter(entry.subentries))
    state = entry.runtime_data.state
    assert state.window_start.isoformat() == before["window_start"]
    assert state.chargers[sid].last_sent_a == 9


async def test_B1_a_step_across_the_hour_starts_a_new_window(
    hass: HomeAssistant, meter: dict[str, str], easee_calls: Calls, freezer: FrozenDateTimeFactory
) -> None:
    entry = await _garage(hass, meter, freezer)
    first = entry.runtime_data.status.window_start
    freezer.move_to(_at(18, 0, 5))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    assert entry.runtime_data.status.window_start == first + timedelta(hours=1)


async def test_C7_U7_setup_commands_go_once_and_circuits_come_from_the_status_entity(
    hass: HomeAssistant, meter: dict[str, str], easee_calls: Calls, freezer: FrozenDateTimeFactory
) -> None:
    freezer.move_to(_at(17, 30))
    device_id = add_easee_charger(hass, "Garage", "EH000001", circuit=("522981", 20.0))
    entry = headroom_entry(hass, meter, [subentry("charger", "Garage", charger_data(device_id))])
    await _load(hass, entry)
    setup = [
        c for c in easee_calls if c[0] in ("set_charger_phase_mode", "set_circuit_offline_limit")
    ]
    assert ("set_charger_phase_mode", {"charger_id": "EH000001", "phase_mode": "3_phase"}) in setup
    assert any(s == "set_circuit_offline_limit" for s, _ in setup)
    assert entry.runtime_data.config.circuits[0].rated_current_a == 20.0
    assert any(s == "set_circuit_dynamic_limit" for s, _ in easee_calls)  # U6: the safety net
    count = len(setup)
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    again = [
        c for c in easee_calls if c[0] in ("set_charger_phase_mode", "set_circuit_offline_limit")
    ]
    assert len(again) == count  # not sent again after the reload


async def test_E2_changing_an_item_reloads_with_the_new_settings(
    hass: HomeAssistant, meter: dict[str, str], easee_calls: Calls, freezer: FrozenDateTimeFactory
) -> None:
    entry = await _garage(hass, meter, freezer)
    sid = next(iter(entry.subentries))
    subentry_obj = entry.subentries[sid]
    hass.config_entries.async_update_subentry(
        entry, subentry_obj, data=dict(subentry_obj.data) | {"max_current_a": 10}
    )
    await hass.async_block_till_done()
    assert entry.runtime_data.config.chargers[0].max_current_a == 10


async def test_N3_the_store_is_removed_with_the_entry(
    hass: HomeAssistant,
    meter: dict[str, str],
    easee_calls: Calls,
    freezer: FrozenDateTimeFactory,
    hass_storage: dict[str, Any],
) -> None:
    entry = await _garage(hass, meter, freezer)
    await hass.config_entries.async_unload(entry.entry_id)
    assert f"headroom.{entry.entry_id}" in hass_storage
    await hass.config_entries.async_remove(entry.entry_id)
    await hass.async_block_till_done()
    assert f"headroom.{entry.entry_id}" not in hass_storage


async def test_L1_T2_S11_loads_thermostats_and_notifications_become_their_actions(
    hass: HomeAssistant, meter: dict[str, str], easee_calls: Calls, freezer: FrozenDateTimeFactory
) -> None:
    from homeassistant.core import ServiceCall

    from custom_components.headroom.core import (
        Notify,
        SetChargerLimit,
        SetThermostat,
        TurnOffLoad,
        TurnOnLoad,
    )

    calls: list[tuple[str, str, dict[str, Any]]] = []

    async def record(call: ServiceCall) -> None:
        calls.append((call.domain, call.service, dict(call.data)))

    hass.states.async_set("switch.heater", "on")
    hass.states.async_set("climate.living", "heat", {"temperature": 21, "hvac_action": "heating"})
    freezer.move_to(_at(17, 30))
    entry = headroom_entry(
        hass,
        meter,
        [
            subentry(
                "load",
                "Heater",
                {"name": "Heater", "entity_id": "switch.heater", "rated_power_w": 2000},
            ),
            subentry(
                "thermostat",
                "Living",
                {"name": "Living", "entity_id": "climate.living", "rated_power_w": 1500},
            ),
        ],
        notify_target="notify.mobile_app_phone",
    )
    await _load(hass, entry)
    # After loading: Headroom's switch platform loads the switch integration, whose own
    # turn_on and turn_off would replace these stand-ins.
    for domain, service in (
        ("switch", "turn_off"),
        ("switch", "turn_on"),
        ("climate", "set_temperature"),
        ("notify", "mobile_app_phone"),
    ):
        hass.services.async_register(domain, service, record)
    ids = {s.title: sid for sid, s in entry.subentries.items()}
    sender = entry.runtime_data.sender
    await sender.send(
        [
            TurnOffLoad(ids["Heater"], "Heater turned off"),
            TurnOnLoad(ids["Heater"], "Heater turned on"),
            SetThermostat(ids["Living"], 18.0, "Living turned down"),
            Notify("Another service keeps changing the limit"),
            SetChargerLimit("no such charger", 10, "nowhere"),  # logged, not raised
        ],
        dry_run=False,
    )
    assert calls == [
        ("switch", "turn_off", {"entity_id": "switch.heater"}),
        ("switch", "turn_on", {"entity_id": "switch.heater"}),
        ("climate", "set_temperature", {"entity_id": "climate.living", "temperature": 18.0}),
        (
            "notify",
            "mobile_app_phone",
            {"title": "Headroom", "message": "Another service keeps changing the limit"},
        ),
    ]
    last = sender.log[-1]
    assert not last.sent and last.error and "no charger" in last.error
    calls.clear()
    await sender.send([TurnOffLoad(ids["Heater"], "x"), Notify("still told")], dry_run=True)
    assert calls == [
        ("notify", "mobile_app_phone", {"title": "Headroom", "message": "still told"})
    ]  # N8: nothing to loads, but the user is still told


async def test_U4_a_failed_easee_call_is_logged_and_the_loop_goes_on(
    hass: HomeAssistant, meter: dict[str, str], freezer: FrozenDateTimeFactory
) -> None:
    from homeassistant.core import ServiceCall

    async def refuse(call: ServiceCall) -> None:
        raise AttributeError("easee_hass holds this value already")

    for service in EASEE_SERVICES:
        hass.services.async_register("easee", service, refuse)
    entry = await _garage(hass, meter, freezer)
    failed = [e for e in entry.runtime_data.sender.log if not e.sent]
    assert failed and "AttributeError" in (failed[-1].error or "")
    freezer.tick(timedelta(seconds=10))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED


async def test_N4_a_routine_renewal_is_kept_out_of_the_reason_log_unless_it_fails(
    hass: HomeAssistant, meter: dict[str, str], easee_calls: Calls, freezer: FrozenDateTimeFactory
) -> None:
    """The real home, 2026-12-22: a renewal every 10 minutes filled the 100 entries kept."""
    from homeassistant.core import ServiceCall

    from custom_components.headroom.core import SetCircuitLimit

    entry = await _garage(hass, meter, freezer)
    sender = entry.runtime_data.sender
    garage = next(iter(entry.runtime_data.chargers))
    before = list(sender.log)
    for n in range(3):
        renew = SetCircuitLimit("c1", garage, (20, 20, 20), 15, f"renewed {n}", routine=True)
        await sender.send([renew], dry_run=False)
    assert list(sender.log) == before
    assert sender.last_renewal is not None and sender.last_renewal.reason == "renewed 2"
    assert sum(s == "set_circuit_dynamic_limit" for s, _ in easee_calls) >= 3  # still sent
    await sender.send([SetCircuitLimit("c1", garage, (16, 16, 16), 15, "changed")], False)
    assert sender.log[-1].reason == "changed"  # a change is an action like any other

    async def refuse(call: ServiceCall) -> None:
        raise AttributeError("no answer")

    hass.services.async_register("easee", "set_circuit_dynamic_limit", refuse)
    failing = SetCircuitLimit("c1", garage, (16, 16, 16), 15, "renewal failed", routine=True)
    await sender.send([failing], dry_run=False)
    assert sender.log[-1].reason == "renewal failed" and not sender.log[-1].sent


async def test_E1_settings_that_do_not_fit_together_stop_the_setup_with_the_cores_words(
    hass: HomeAssistant, meter: dict[str, str]
) -> None:
    entry = headroom_entry(hass, meter, [], tariff_steps_kwh="5, 2")
    assert not await hass.config_entries.async_setup(entry.entry_id)
    assert entry.state is ConfigEntryState.SETUP_ERROR
    assert "rising" in (entry.reason or "")


async def test_U6_U8_the_safety_net_is_renewed_before_its_time_to_live_runs_out(
    hass: HomeAssistant, meter: dict[str, str], easee_calls: Calls, freezer: FrozenDateTimeFactory
) -> None:
    freezer.move_to(_at(17, 30))
    device_id = add_easee_charger(hass, "Garage", "EH000001", circuit=("522981", 20.0))
    entry = headroom_entry(hass, meter, [subentry("charger", "Garage", charger_data(device_id))])
    await _load(hass, entry)

    def nets() -> list[dict[str, Any]]:
        return [d for s, d in easee_calls if s == "set_circuit_dynamic_limit"]

    assert [d["time_to_live"] for d in nets()] == [15]  # minutes
    for _ in range(6 * 14):  # 14 minutes in 10 s steps, inside the hour
        freezer.tick(timedelta(seconds=10))
        async_fire_time_changed(hass)
        await hass.async_block_till_done()
    renewed = nets()
    assert len(renewed) == 2
    assert renewed[1]["time_to_live"] == 15


async def test_S13_C19_an_easee_charger_gives_its_reason_and_smart_charging(
    hass: HomeAssistant, meter: dict[str, str], freezer: FrozenDateTimeFactory
) -> None:
    entry = await _garage(hass, meter, freezer)
    (charger,) = entry.runtime_data.chargers.values()
    reading = charger.read(hass)
    assert (reading.reason, reading.smart_charging) == ("ok", False)
    hass.states.async_set("sensor.garage_reason_for_no_current", "limited_by_charger_max_limit")
    hass.states.async_set("switch.garage_smart_charging", "on")
    reading = charger.read(hass)
    assert (reading.reason, reading.smart_charging) == ("limited_by_charger_max_limit", True)
    hass.states.async_set("switch.garage_smart_charging", "unavailable")
    assert charger.read(hass).smart_charging is None


async def test_K2_readings_carry_when_each_draw_last_changed(
    hass: HomeAssistant, meter: dict[str, str], freezer: FrozenDateTimeFactory
) -> None:
    """The core sets a meter sample against the draws from before any change that came after
    it: the charger's power entity, a switch or its power entity, or a thermostat's action."""
    from custom_components.headroom.readers import read_load, read_thermostat

    entry = await _garage(hass, meter, freezer)
    (charger,) = entry.runtime_data.chargers.values()
    freezer.move_to(_at(17, 30, 20))
    hass.states.async_set("sensor.garage_power", "0", {"unit_of_measurement": "kW"})
    assert charger.read(hass).power_changed_at == _at(17, 30, 20)

    freezer.move_to(_at(17, 30, 30))
    hass.states.async_set("switch.heater", "on")
    hass.states.async_set("sensor.heater_power", "2000", {"unit_of_measurement": "W"})
    freezer.move_to(_at(17, 30, 40))
    hass.states.async_set("sensor.heater_power", "0", {"unit_of_measurement": "W"})
    load = read_load(hass, {"entity_id": "switch.heater", "power_entity": "sensor.heater_power"})
    assert (load.power_w, load.power_changed_at) == (0.0, _at(17, 30, 40))
    assert read_load(hass, {"entity_id": "switch.heater"}).power_changed_at == _at(17, 30, 30)

    hass.states.async_set("climate.hall", "heat", {"hvac_action": "idle", "temperature": 21})
    freezer.move_to(_at(17, 30, 50))
    hass.states.async_set("climate.hall", "heat", {"hvac_action": "heating", "temperature": 21})
    hall = read_thermostat(hass, {"entity_id": "climate.hall"})
    assert (hall.heating, hall.power_changed_at) == (True, _at(17, 30, 50))
