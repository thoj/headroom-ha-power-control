# Home Assistant probe (throwaway)

This is a throwaway integration with the domain `head_probe`. HACS installs it from this
repository: HACS takes the first folder in `custom_components/`, and `head_probe` sorts before
`headroom`. It answers the eight Home Assistant questions in
[step 0 of the implementation plan](../../docs/Implementation.md). None of its code is kept. Only
the results table at the bottom is kept, and it goes into the Requirements tab.

The probe reads the meter entities, shows projected hour use, and sets one Easee charger's
dynamic limit from a number entity. It answers each question in three places:

- **Answer sensors:** `sensor.headroom_probe_q1_answer` to `sensor.headroom_probe_q8_answer`
  (diagnostic). The state is a short answer. The `details` attribute holds the measurements.
  Details are left out of the recorder.
- **Log lines:** every line starts with `Q1` to `Q8`.
- **Report:** the **Log probe report** button writes all eight answers to the log and to a
  notification. **Download diagnostics** on the integration page gives every detail as JSON.

## Safety

The level 5 rules in [Testing.md](../../docs/Testing.md) apply.

- All Easee calls go through `easee.async_call_easee`. It only allows
  `easee.set_charger_dynamic_limit`, and it refuses `set_charger_max_limit` and
  `set_circuit_max_limit` by name.
- The probe sends nothing by itself. A limit is sent only when someone changes the number or
  presses a button. The control-like step computes `would_set_a` but never sends it.
- The limit goes out without a time to live, as U5 requires. You can set a time to live in the
  options.
- The first dynamic limit the charger reports is stored as `initial_limit` and logged as a
  warning. **Restore initial limit** sends it back.
- A person is present and the car is plugged in while limits are changed.

## Install

1. In HACS, open the menu > **Custom repositories**, add
   `https://github.com/thoj/headroom-ha-power-control` as type **Integration**, then open it and
   choose **Download**. Or copy `custom_components/head_probe/` from this repository to
   `config/custom_components/head_probe/` by hand.
2. Turn on info logging for the probe in `configuration.yaml`, or use **Enable debug logging**
   on the integration page after setup:

   ```yaml
   logger:
     logs:
       custom_components.head_probe: info
   ```

3. Restart Home Assistant.
4. Go to Settings > Devices & services > Add integration > **Headroom probe (throwaway)**.

## What to do on the real home

| Q | Steps |
| --- | --- |
| Q4 | During setup, open each picker. Write down which sensors the power picker offers, filtered by device class power. Write down which sensors the hour picker offers, filtered by a computed list of Wh and kWh sensors. Check that the charger picker offers only Easee chargers, and try a sensor with the wrong unit. After setup, Q4 shows how many W or kW sensors the device class filter hid. |
| Q1 | Set **Charger dynamic limit** to a safe value, for example 10 A, then press **Test all targets**. This sends the same value once with `device_id` in the data, once as `target`, and once with `charger_id`. Q1 shows which ones worked. Q1's details list the action's fields from its `services.yaml`. |
| Q2 | Q2 guesses which entities give status, power and the dynamic limit. If one is missing, enable it in the Easee device (some are disabled by default) and reload the probe. Change the limit 3 to 5 times, at least a minute apart and fewer than 20 times in 10 minutes. Q2 gives the update interval of each entity, and the read-back delay of each change. The `first_change` in the details shows which entity moved first after each call. |
| Q3 | Leave the probe running for at least two full clock hours. Q3 compares state changes with same-value writes, which Home Assistant reports as `state_reported` and not `state_changed`. It also gives how many seconds after :00 the hour entity resets, and how far it is from integrated power. |
| Q5 | On the integration page, add a charger, a car and a load (the **+** menu). Then delete one, reconfigure one, and change an option. Each item gets its own device and sensor. Q5 records each change, how it was applied (in place or by reload) and how long it took. No restart is needed. |
| Q6 | Within one clock hour, reload the integration, then restart Home Assistant. Q6 should show that the hour total was restored, along with the gap and the load count. |
| Q7 | After an hour or more, read Q7: step count per trigger, step time, event loop lag (sampled every second) and drift of the 10 second timer. |
| Q8 | Reload the browser, edit a dashboard, choose **Add card** and search for "Headroom probe card". Add the card. Q8 counts each time the card renders in a browser. If resources are kept in YAML, set the option **How the test card is registered** to **Extra frontend module** and try again. |
| End | Press **Restore initial limit** and check the limit in the Easee app. Press **Log probe report** and download diagnostics. Copy the answers into the table below. Delete the integration, which also removes its store and its Lovelace resource. Then delete the folder and restart. |

## How the probe works

- **Setup:** a UI config flow with no YAML. The power picker uses `EntitySelector` with
  `filter=EntityFilterSelectorConfig(domain="sensor", device_class="power")`, and checks the
  unit on submit. The hour picker uses `include_entities` with every Wh or kWh sensor. The
  charger picker uses `DeviceSelector` with `filter=DeviceFilterSelectorConfig(integration="easee")`.
  The entity selector has no unit filter of its own.
- **Adding and removing items:** chargers, cars and loads are config subentries, added with
  `ConfigFlow.async_get_supported_subentry_types` and `ConfigSubentryFlow`. The update
  listener adds new subentries in place, through `async_add_entities(..., config_subentry_id=...)`.
  Home Assistant itself removes the entities and devices of a deleted subentry. Option changes
  and subentry reconfigures reload the entry. A plain `OptionsFlow` is used, because
  `OptionsFlowWithReload` cannot be combined with update listeners.
- **Stored state:** `helpers.storage.Store` with the key `head_probe.<entry_id>`. It writes
  30 s after a change with `async_delay_save`, which also writes when Home Assistant stops. It
  also writes directly on unload.
- **Control-like step:** `async_track_time_interval` every 10 s, plus
  `async_track_state_change_event` and `async_track_state_report_event` on the meter entities.
- **Test card:** `hass.http.async_register_static_paths([StaticPathConfig(...)])` in `async_setup`.
  In Lovelace storage mode, an item is created in `hass.data[LOVELACE_DATA].resources`. In
  YAML mode only the resource line is logged. The other way to load the card is
  `frontend.add_extra_js_url`, which also works with YAML dashboards. The card pushes itself
  to `window.customCards` and fires `head_probe_card_loaded` over the websocket
  (`fire_event`, which needs an admin user).
- **YAML resource line**, under `lovelace:` with `resource_mode: yaml` (since 2026.2, `mode: yaml`
  is deprecated):

  ```yaml
  resources:
    - url: /head_probe/headroom-probe-card.js?v=0.0.1
      type: module
  ```

## Results

Filled in on the real home. Home Assistant version: ____ Easee integration version: ____

| Q | Question | Answer |
| --- | --- | --- |
| Q1 | Can the integration call the Easee actions for a charger picked in setup, and how is that charger named in the call? | |
| Q2 | Which Easee entities give status, power and the reported limit, and how fast do they update? | |
| Q3 | How often do the meter entities update, and is the hour import entity usable as it is? | |
| Q4 | Does a setup flow with entity pickers filtered by unit work as planned? | |
| Q5 | Which Home Assistant mechanism lets chargers, cars and loads be added and removed without a restart? | |
| Q6 | How is state stored so that it survives a restart? | |
| Q7 | Can the control step run every 10 seconds, and on every meter update, without slowing Home Assistant? | |
| Q8 | Can the integration serve a one-line test card and register it by itself, so it shows up in the card picker? | |
