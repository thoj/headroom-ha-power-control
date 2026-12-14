# Home Assistant probe (throwaway)

This is a throwaway integration with the domain `head_probe`. HACS installs it from this
repository: HACS takes the first folder in `custom_components/`, and `head_probe` sorts before
`headroom`. It answers the eight Home Assistant questions in
[step 0 of the implementation plan](../../docs/Implementation.md). None of its code is kept. Only
the results table at the bottom is kept, and it goes into the Requirements tab.

The probe reads the meter entities, shows projected hour use, and sets one Easee charger's
dynamic limit from a number entity. It also records a two-car charging session on its own
(see [Two-car session](#two-car-session)). It answers each question in three places:

- **Answer sensors:** `sensor.headroom_probe_q1_answer` to `sensor.headroom_probe_q8_answer`,
  plus, for the two-car session and the Step 2 checks, `sensor.headroom_probe_circuit_answer`,
  `_pause_test_answer`, `_status_values_answer`, `_power_freshness_answer`,
  `_session_energy_answer`, `_car_soc_answer`, `_phase_switch_test_answer`,
  `_0_a_limit_test_answer`, `_resume_order_test_answer` and `_plug_in_limits_answer` (all
  diagnostic). The state is a short answer. The `details` attribute holds the measurements.
  Details are left out of the recorder.
- **Log lines:** every line starts with `Q1` to `Q8`.
- **Report:** the **Log probe report** button writes all answers, the circuit summary
  included, to the log and to a notification. **Download diagnostics** on the integration page
  gives every detail as JSON, and the whole timeline.

## Safety

The level 5 rules in [Testing.md](../../docs/Testing.md) apply.

- All Easee calls go through `easee.async_call_easee`. It only allows
  `easee.set_charger_dynamic_limit`, `easee.action_command` with `pause` or `resume`, and
  `easee.set_circuit_dynamic_limit` in two shapes only (below). It refuses every other action,
  and `set_charger_max_limit`, `set_circuit_max_limit`, `set_charger_phase_mode` and
  `set_circuit_offline_limit` by name.
- `set_charger_dynamic_limit` must give `current` as a number of 6 A or more. The one exception
  is exactly 0 A, and only when the caller passes `allow_zero=True`, which only the 0 A limit
  test does. 1 to 5 A is always refused, and so is 0 A from anything else (the number, **Test
  all targets**, **Restore initial limit**, the split test).
- `set_circuit_dynamic_limit` must name the circuit in the data with exactly one of
  `device_id`, `charger_id` or `circuit_id`, give `current_p1`, `current_p2`, `current_p3` and
  `time_to_live` as whole numbers (0 to 40 A), and keep phase 1 at 6 A or more. Unequal phases
  (a phase cut) need a time to live of 1 to 5 minutes, so they always expire by themselves.
  Equal phases (the restore) may have any time to live, 0 included.
- The probe sends nothing by itself. A limit is sent only when someone changes the number or
  presses a button. The control-like step computes `would_set_a` but never sends it. Watching
  both chargers, recording the timeline and the plug-in limits summary send nothing.
- **Run circuit split test** is the only button that sends limits to the second charger. It
  never sets less than 6 A or more than a charger's starting limit, sends no time to live (even
  if one is set in the options), and always puts both starting limits back.
- **Run pause/resume test** and **Run resume order test** are the only buttons that send
  `pause` and `resume`. The pause/resume test always sends `resume` at the end, and at once when
  it is aborted.
- **Run phase switch test** is the only button that sends the circuit dynamic limit. It sends
  the phase cut with a 5 minute time to live and always sends the restore (all three phases at
  the circuit rating, no time to live) afterwards, at once if a call fails or the test is
  aborted. After a restart it sends nothing; the 5 minute time to live ends the cut.
- **Run 0 A limit test** is the only button that can send 0 A, and only to the charger picked
  in setup. It runs only when pressed. It always sends the dynamic limit it read before the
  test back afterwards (one retry), also when the 0 A call fails or times out, and at once on a
  second press, on unload and when Home Assistant stops. A marker is saved just before the 0 A
  call; if Home Assistant dies mid-test, the next start warns and sends nothing. A charger
  dynamic limit sent with no time to live does not end by itself, so the limit must then be
  set back by hand.
- **Run resume order test** runs only when pressed, only on the charger picked in setup, and
  only while it charges. It sends `pause`, `resume`, then a dynamic limit of 8 A (7 A if the
  limit was 8 A) with no time to live, then the limit it read before the pause. It sends nothing
  below 6 A and needs no change to the guard. Whenever the pause was attempted, the limit from
  before is sent back (one retry), also when a call fails, and at once on a second press, on
  unload and when Home Assistant stops. If the charger may still be paused (resume not sent, or
  it failed), it sends `resume` first (one retry) and waits up to 10 s for the reported limit to
  change. A marker is saved just before the pause; if Home Assistant dies mid-test, the next
  start warns and sends nothing. Check then that the charger is resumed and set its limit back
  by hand.
- Only one of the five tests (split, pause/resume, phase switch, 0 A limit, resume order) runs
  at a time.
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
| End | Press **Restore initial limit** and check the limit in the Easee app. Press **Log probe report** and download diagnostics. Copy the answers into the table below. Delete the integration, which also removes its stores and its Lovelace resource. Then delete the folder and restart. |

## Two-car session

The probe watches the charger picked in setup and every charger subentry (add Venstre with
the **+** menu if it is not there). Without anyone doing anything it records:

- **Timeline:** every state change of each charger's status, power, current, output limit,
  dynamic charger limit, reason for no current, phase mode, online, session energy and
  lifetime energy entities, of each charger's smart charging switch (when it has one), of the
  meter power entity, and of the car state of charge sensors picked in the options. `unavailable` and `unknown` are recorded as states. Changes of
  attributes only are counted, not recorded.
- **Flapping:** each change to unavailable or unknown is counted per entity, with its time and
  how long it lasted. Changes within 10 s of each other count as one burst. Q2 shows the totals.
- **Circuit summary** (`sensor.headroom_probe_circuit_answer`): how long both chargers charged
  at the same time, each charger's current against its reported limit while both charged, and
  the summed current against the circuit rating (`circuit_ratedCurrent` from the status
  attributes, else 20 A).
- **Status values** (`sensor.headroom_probe_status_values_answer`): every status value each
  charger reported, with first and last seen and the total time in it, and the reasons for no
  current seen while not charging. This is what maps Easee statuses onto connected, charging,
  paused, done and error.
- **Power freshness** (`sensor.headroom_probe_power_freshness_answer`): how often power,
  current and session energy update, while charging and otherwise (min, average, 90th
  percentile, maximum, longest gap while charging). Same-value writes (`last_reported`) count
  as updates and are counted on their own.
- **Session energy** (`sensor.headroom_probe_session_energy_answer`): a session runs from the
  status leaving `disconnected` to its return. Per session: the session energy at plug-in,
  when it first drops (resets) relative to plug-in and to the charging start, and the energy
  gained against the integral of charger power (kWh and %).
- **Car SoC** (`sensor.headroom_probe_car_soc_answer`): pick one or more car state of charge
  sensors in the options (**Car state of charge sensors**, any sensor with device class battery
  or unit %). For each: changes and same-value writes, intervals, the longest time it stayed
  unchanged while still being written, unavailable spells, and whether it updates while a car
  charges. The answer says whether the 6 hour freshness rule should use `last_changed` or
  `last_reported`.
- **Plug-in limits** (`sensor.headroom_probe_plug_in_limits_answer`): see
  [Plug-in limits](#plug-in-limits).
- **Limit changes by others** (`sensor.headroom_probe_limit_changes_by_others_answer`): see
  [Limit changes by others](#limit-changes-by-others).

Before the session:

- Enable the disabled Easee entities on both chargers (current, output limit, reason for no
  current, phase mode, online, lifetime energy), then reload the probe. Q2's details list the missing ones under
  `missing_roles_and_disabled_entity`.
- Check the circuit dynamic limit in the Easee app. An earlier time-to-live test may have left
  it lower than 20 A, which would cap both cars.
- Tibber smart charging may delay the start, or pause and resume charging on its own. The
  timeline records that too.

The split test needs someone present, with both cars charging:

1. Check that both status entities show `charging`. Otherwise the button refuses, with a
   notification.
2. Press **Run circuit split test**. It records both dynamic limits as the starting limits,
   then holds three steps of about 3 minutes each: Høyre 6 A and Venstre at its starting limit,
   then Høyre at its starting limit and Venstre 6 A, then both 10 A (lower if a starting limit
   is lower). It records each charger's average current, power and reported limit per step.
3. It stops if either car has not charged for 60 s, if the button is pressed again, or if
   the probe is unloaded. A shorter stop, such as Høyre's car stopping for about 6 s and
   starting again by itself, does not stop it: the step goes on, and the stop is listed under
   the step's `stops`. It then puts both starting limits back. A notification shows the result.
   Check both limits in the Easee app afterwards. If Home Assistant dies during the test, the
   probe says so at the next start and shows the starting limits; it does not send them by
   itself.

The pause/resume test needs someone present, with a car charging:

1. Press **Run pause/resume test**. It picks the first watched charger that reports
   `charging` (Høyre first), and refuses otherwise. It records status, power, current and the
   status attributes, then sends `easee.action_command` `pause` (with `device_id`).
2. For 90 s it records every change of status, power, current and reason for no current, with
   the delay after the call and the status attributes that changed. Then it sends `resume`
   and records 120 s more.
3. Pressing the button again, unloading the probe or stopping Home Assistant sends `resume` at
   once. `resume` is always sent at the end, with one retry; a notification says if it failed.
   If Home Assistant dies during the test, the next start says the charger may still be paused.
4. The answer shows the status sequence after pause and after resume, when power reached zero
   and came back. Easee has no `paused` status of its own, so this shows what Headroom will see.

### Phase switch test

What it answers: when the circuit dynamic limit drops to one phase, how fast each charger on
the circuit moves to one phase, whether charging stops and for how long, and how fast it goes
back to three phases and resumes when the limit comes back. Høyre's phase mode is auto, so it
should follow the circuit limit.

It needs someone present and a car connected (charging is best, so the phase change shows in
power and current):

1. Enable on both chargers, then reload the probe: **current**, **output limit**, **reason
   for no current** and **phase mode**. Enable **dynamic circuit limit** too; easee_hass puts
   it only on the circuit's master charger, disabled. It is the only way to read the circuit
   limit back. The test notes in `before.<charger>.missing_or_disabled` which ones are still
   missing.
2. Press **Run phase switch test**. It refuses, with a notification and the reason in the
   answer sensor, if no charger on the circuit has a car connected (status `awaiting_start`,
   `charging`, `completed`, `ready_to_charge`, `awaiting_authorization` or `de_authorizing`), if
   the split, pause/resume, 0 A limit or resume order test is running, or if
   `easee.set_circuit_dynamic_limit` is missing.
3. It records both chargers on the circuit every 2 s: 30 s baseline, then it sends
   `easee.set_circuit_dynamic_limit` with `device_id` (of the charger picked in setup; easee_hass
   looks up its circuit), `current_p1` = circuit rating, `current_p2` = `current_p3` = 0,
   `time_to_live` = 5 (minutes), and records 3 minutes. Then it sends all three phases at the
   rating with `time_to_live` = 0 (no expiry, so the circuit can never fall back to the unknown
   offline limit afterwards) and records 2 more minutes. The rating is `circuit_ratedCurrent`
   from the status attributes (20 A on the real home).
4. Each sample has status, power (W), current (the `current` entity, the highest phase
   current) and its per-terminal currents, reported dynamic charger limit, output limit, reason
   for no current, Easee's `outputPhase` from the status attributes, the circuit limit if its
   entity is enabled, and a phase estimate: power / (current x 230 V), rounded to 1 or 3 (empty
   below 1 A or 100 W). Only samples where something changed are kept.
5. Press the button again to restore at once. Unloading the probe or stopping Home Assistant
   also restores at once.

easee_hass skips a `set_circuit_dynamic_limit` with `time_to_live` 0 silently when the values it
holds for the circuit already match. The test reads those values (read only) before the switch
and before the restore, and says so if the restore may have been skipped. Check the circuit in
the Easee app after the test either way.

What to send back: the state of `sensor.headroom_probe_phase_switch_test_answer`, and
`summaries.phase_switch.details.last` from the diagnostics download (the notification has the
short version). Per charger the summary has `phases_before`, `phases_during` and
`phases_after` (estimate and `outputPhase`), `to_one_phase_after_s` and
`to_three_phases_after_restore_s`, `kept_charging_through_switch`, `stops_after_switch` with
`stop_seconds_from_switch` and `stop_seconds_from_restore`, `resumed` and
`charging_after_restore_s`, the first change of status, current and phases after each call,
and the status sequences. `action` lists the exact fields sent and the fields easee_hass
lists; `calls` has each call with its time and any error; `timeline` (columns in
`timeline_columns`) has every sample that changed.

### 0 A limit test

What it answers: Headroom's limits-only mode (O6, O7 in the requirements) stops a charger by
setting its dynamic limit to 0 A instead of pausing it, and later lifts it to 6 A and expects
charging to start again by itself. This test checks on a real charger whether Easee accepts
0 A through `easee.set_charger_dynamic_limit`, what status, reason for no current, power and
dynamic limit the charger reports at 0 A, and whether charging comes back by itself when the
limit is raised again.

Safety rules:

- It runs only when **Run 0 A limit test** is pressed, never by itself.
- 0 A can only come from this test: the guard refuses any charger dynamic limit below 6 A, and
  lets exactly 0 A through only with the flag this test passes.
- The limit is always put back: the value the charger reported just before 0 A, with no time
  to live and one retry, also when the 0 A call fails or times out, and at once on a second
  press, on unload and when Home Assistant stops.
- Nothing is sent after a restart mid-test. The 0 A limit has no time to live, so it does not
  end by itself: the next start shows a warning, and you must set the limit back by hand (in
  the Easee app, or with the probe's **Charger dynamic limit** number).

Run it once with a car charging on the charger picked in setup (Høyre) and smart charging as
usual (on, Tibber), with someone present:

1. Enable the charger's **dynamic charger limit**, **reason for no current**, **current** and
   **output limit** entities if they are still disabled, then reload the probe. The test notes
   in `before.missing_or_disabled` which ones are still missing. The smart charging switch is
   recorded too when it is found.
2. Press **Run 0 A limit test**. It refuses, with a notification and the reason in the answer
   sensor, if the pause/resume, phase switch, split or resume order test is running, if
   `easee.set_charger_dynamic_limit` is missing, if the charger is not charging (status
   `charging` and power above 0.5 kW), or if its dynamic limit cannot be read or is below 6 A.
3. It records the charger every 2 s (only rows where something changed): 30 s baseline. Then
   it reads the dynamic limit again, saves the marker, and sends
   `easee.set_charger_dynamic_limit` with the charger named as the other limit calls name it
   (`device_id` on the real home) and `current: 0`, no `time_to_live`. It records 2 minutes,
   then sends the recorded limit the same way (for example `current: 16`) and records 3 more
   minutes. If charging stopped during the baseline, it stops without sending anything.
4. Each row has status, power (W), current, reported dynamic limit, output limit, reason for
   no current, smart charging and session energy.
5. Press the button again to put the limit back at once.

easee_hass does not send `set_charger_dynamic_limit` when it already holds the value asked for
(and `time_to_live` is 0); the action then fails instead. If the 0 A call never took effect, the
restore therefore fails twice although the charger is fine: the test then checks the reported
limit, and counts the restore as done when the charger reports the recorded limit. The values
easee_hass holds are recorded (read only) before the 0 A call and before the restore. Check the
limit in the Easee app after the test either way.

What to send back: the state of `sensor.headroom_probe_0_a_limit_test_answer`, and its
`details` attribute, or `summaries.zero_limit.details` from the diagnostics download (`last` is
the last test in full, `earlier` holds summaries of up to 4 earlier ones). The summary has
`limit_before_a` and `restored_value_a`, `zero_call_accepted` (with `zero_call_error`),
`reported_zero_limit` and when, `power_zero_after_s`, `at_zero` (statuses, reasons for no
current, dynamic limits, output limits, currents and smart charging seen at 0 A),
`charging_back` and `charging_back_after_s` (power above 0.5 kW within 3 minutes after the
restore), `status_charging_after_s`, `limit_back_after_s`, `status_sequence` per window,
`disconnected_seen`, `completed_seen`, `session_energy_reset_seen` and `session_end_seen`, and
`limit_back_at_end`. `calls` has each call with its exact data, time and any error;
`timeline` (columns in `timeline_columns`) has every row that changed.

### Resume order test

What it answers: on the real home, `easee.action_command` `pause` set the charger dynamic limit
to 0 A, and `resume` set it to 32 A about 2 s after the call (the call took about 270 ms), not
back to what it was. Headroom therefore resumes first and sends its own limit at the next 10 s
step, because a limit sent before the resume is overwritten. This test checks what happens to a
limit sent the moment the resume call returns: does it survive, or does Easee's 32 A land after
it and win?

Safety rules:

- It runs only when **Run resume order test** is pressed, never by itself, on the charger picked
  in setup (Høyre), with the charger named as the other limit calls name it (`device_id` on the
  real home). `pause` and `resume` go with `device_id`, like the pause/resume test.
- Everything goes through the guard unchanged. X is 8 A (7 A when the limit before is 8 A), so
  it differs from the limit before and from 32 A and is never below 6 A.
- The limit read just before the pause (L0) is always sent back, with no time to live and one
  retry, whenever the pause was attempted: also when a call fails or times out, and at once on a
  second press, on unload and when Home Assistant stops. If the charger may still be paused
  (resume not sent, or it failed), `resume` is sent first (one retry) and the reported limit gets
  up to 10 s to change before L0 goes out, so L0 is not overwritten.
- Nothing is sent after a restart mid-test. The next start shows a warning: check in the Easee
  app that the charger is resumed, and set its dynamic limit back to L0 by hand (or with the
  probe's **Charger dynamic limit** number).

Run it once with a car charging on Høyre and smart charging as usual (on, Tibber), with someone
present:

1. Enable the charger's **dynamic charger limit**, **reason for no current**, **current** and
   **output limit** entities if they are still disabled, then reload the probe.
2. Press **Run resume order test**. It refuses, with a notification and the reason in the answer
   sensor, if the pause/resume, phase switch, split or 0 A limit test is running, if
   `easee.action_command` or `easee.set_charger_dynamic_limit` is missing, if `action_command`
   does not list `pause` and `resume`, if the charger is not charging (status `charging` and
   power above 0.5 kW), or if its dynamic limit cannot be read or is below 6 A.
3. It records the charger every second (only rows where something changed) and every change of
   the dynamic limit, status, reason for no current and output limit as it happens (timed to
   0.01 s, so a value that lasts less than a second still shows): 20 s baseline. Then it reads
   L0 again, saves the marker and sends `pause`. It watches 45 s, then sends `resume` and, as
   soon as that call returns, `easee.set_charger_dynamic_limit` with `current: X` and no
   `time_to_live`. Nothing runs between the two calls. It watches 90 s, then sends L0 back the
   same way (for example `current: 20`). If charging stopped during the baseline, it stops
   without sending anything.
4. Each row has status, power (W), current, reported dynamic limit, output limit, reason for no
   current and smart charging.
5. Press the button again to resume (if needed) and put the limit back at once.

What to send back: the state of `sensor.headroom_probe_resume_order_test_answer`, and its
`details` attribute, or `summaries.resume_order.details` from the diagnostics download (`last`
is the last test in full, `earlier` holds summaries of up to 4 earlier ones). The summary has:

- `limit_after_resume_sequence`: `[seconds, value]` pairs counted from the start of the resume
  call, beginning with the value just before it (0 A after the pause).
- `final_limit_a` and `x_survived`: true if the reported limit settled on X and stayed there to
  the end of the 90 s, false if it ended at 32 A or anything else, empty if the 90 s were cut
  short. `x_seen` and `x_settled_after_s` too.
- `saw_32`, `saw_32_after_s` (first time) and `saw_32_times_s`.
- `resume_call_ms`, `x_sent_ms_after_resume_call` and `x_returned_ms_after_resume_call`; each
  call in `calls` also has `ms_from_resume_call`.
- `charging_back` and `charging_back_after_s` (power above 0.5 kW after resume),
  `status_charging_after_s`, `reason_sequence_after_resume`, `output_limit_sequence_after_resume`.
- `status_sequence` per window (baseline, paused, after_resume, restore).
- `limit_before_a` (L0), `restored_value_a`, `restored`, `restore` (whether resume was sent
  first, how long the limit took to change, how L0 went), `limit_at_end_a` and
  `limit_back_at_end`.

### Plug-in limits

What it answers: a few seconds after each plug-in on the real home, something other than the
probe (Tibber or Easee smart charging) set the dynamic limit to 4 A, which stopped charging
(`awaiting_start`, `max_dynamic_charger_current_too_low`); 15 to 30 s later it set 20 A on both
chargers at once and charging started. This summary records that pattern for every plug-in. It
is passive and sends nothing.

It is built from the timeline, like the status and session summaries, when the probe starts and
then live. A plug-in is a charger's status leaving `disconnected`. For the first 5 minutes after
it, each change of the reported dynamic limit is listed with the seconds from plug-in, the
status and reason for no current known at that moment, and whether the probe sent it. The first
time the status says `charging` is recorded, and so is the smart charging switch at plug-in when
the charger has one (`switch.<charger>_smart_charging`, recorded in the timeline from 0.0.6 on).
`unavailable` keeps the last value, so a flap is not a change. A restart closes an open
plug-in, and a status change right after a restart does not count as one. The last 10 plug-ins
per charger are kept.

A change is marked `probe` when a probe test (split, pause/resume, phase switch, 0 A limit,
resume order) was running on that charger at the time, from its start to 30 s after its end, or
when a probe limit call (the number, **Test all targets**, **Restore initial limit**, the split
test) went to that charger up to 30 s before. Otherwise it is `other`. This uses what the probe
already records: the tests' kept results (with start and end times) and the last 30 limit calls.
Limit calls are only known since the last restart, so a number change before a restart counts
as `other`.

The answer has one line per charger for its latest plug-in, for example
`Høyre 17:32: 32 > 4 @5 s (other) > 20 @17 s (other); charging @21 s`. What to send back:
`summaries.plugin_limits.details` from the diagnostics download: `per_charger` lists each
plug-in with `limit_at_plug_in_a`, `smart_charging_at_plug_in`, `changes` (`after_s`, `from_a`,
`to_a`, `status`, `reason_no_current`, `by`, `probe_sends`), `charging_after_s` and
`unplugged_after_s`; `probe_sends` lists the probe send windows used.

### Limit changes by others

What it answers: with smart charging off, Høyre's reported limit changed from 32 A to 20 A (its
value before a pause) 50 s after a resume, and neither the probe nor the user sent it. The
plug-in summary only covers the first 5 minutes after a plug-in. This one keeps every change of
each charger's reported dynamic limit, at any time of day, to show who else sets it and when:
after every resume, at set times, or at random. It is passive and sends nothing, so it can run
overnight.

It is built from the timeline, when the probe starts and then live. Each change is listed with
its time, the old and new value, the status, reason for no current and smart charging switch
known at that moment, and the seconds since the charger was plugged in. `unavailable` keeps the
last value, so a flap is not a change, and values first seen after a restart are not a change.
The last 200 changes per charger are kept, as far back as the timeline goes.

Each change is marked:

- `probe`: up to 15 s after a call the probe sent to that charger: a limit call (the number,
  **Test all targets**, **Restore initial limit**, the split test) or a call of the pause,
  phase switch, 0 A or resume order test. `since_probe_call_s` and `last_probe_call` say which.
- `during probe test`: while a probe test ran on that charger, but not right after one of its
  calls, such as the 20 A that came 50 s after a resume.
- `other`: anything else.

Limit calls are known since the last restart (the last 30), test calls as long as a test keeps
its full record; earlier tests kept only as summaries count as test windows.

The answer has one line per charger with how many changes were not the probe's and the last
three, for example `Høyre: 2 not by the probe; 19:53:58 32>20 A (during test, 50.0 s after a
probe call); 22:00:00 20>16 A (charging)`. What to send back:
`summaries.foreign_limits.details` from the diagnostics download: `per_charger` lists each
change (`at`, `from_a`, `to_a`, `status`, `reason_no_current`, `smart_charging`,
`since_plug_in_s`, `by`, `since_probe_call_s`, `last_probe_call`), and `counts` totals them.

After the session, press **Log probe report** and download diagnostics. The circuit summary
and the split test results are under `summaries.circuit`, the pause/resume test under
`summaries.pause`, the phase switch test under `summaries.phase_switch`, the 0 A limit test under
`summaries.zero_limit`, the resume order test under `summaries.resume_order`, the plug-in
limits under `summaries.plugin_limits`, the other Step 2 checks under `summaries.status`, `summaries.freshness`,
`summaries.session` and `summaries.soc`, and the timeline and flapping counts under
`timeline`.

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
- **Chargers:** the charger picked in setup and every charger subentry, also ones added or
  deleted at runtime. Each gets its own role guesses (matched by translation key, unique_id
  suffix or entity id suffix), update intervals and read-backs.
- **Timeline:** a ring buffer of 60,000 samples `[unix time, entity id without domain, state]`,
  which holds well over 24 hours at the rates seen on the real home. It has its own store,
  `head_probe.<entry_id>.timeline`, written 5 minutes after the first unsaved sample, on
  unload and when Home Assistant stops. Start and stop markers show restart gaps.
- **Circuit summary:** built from the timeline sample by sample, time-weighted. An unavailable
  state keeps the last known value, and gaps over 15 minutes and restarts are not counted.
  The split test runs in the background and calls only `easee.set_charger_dynamic_limit`
  through `easee.async_call_easee`.
- **Status values and session energy:** also built from the timeline sample by sample, when
  the probe starts and then live. Power is integrated between timeline samples, which the
  meter keeps about 10 s apart.
- **Freshness:** `async_track_state_change_event` and `async_track_state_report_event` on each
  charger's power, current and session energy entities and on the car SoC sensors. A
  `state_reported` event is a same-value write: `last_reported` moves, `last_changed` does
  not. Counts and interval stats (the last 500 intervals for the 90th percentile) are kept in
  the timeline's store; the timeline itself only holds changes.
- **Pause/resume test:** a background task, like the split test. Its results and a marker
  for a test still running are kept in the timeline's store.
- **Phase switch test:** a background task too, polling every 2 s. Its last 5 results, and a
  marker written just before the phase cut is sent, are kept in the timeline's store. The
  marker is cleared once the restore went through; still set at the next start, it gives a
  warning and nothing is sent. The answer sensor shows the last test in full and earlier ones
  as summaries.
- **0 A limit test:** built like the phase switch test: a background task polling every 2 s,
  its last 5 results and a marker written just before the 0 A call kept in the timeline's
  store. It calls `easee.async_call_easee` directly with `allow_zero=True` for the 0 A call
  only, not through the number's code path.
- **Resume order test:** built like the 0 A limit test, polling every second, plus a state
  change listener on the dynamic limit, status, reason for no current and output limit. Its last
  5 results (the last in full, earlier ones as summaries) and a marker written just before the
  pause are kept in the timeline's store. It calls `easee.async_call_easee` directly; the X call
  is awaited straight after the resume call, with nothing in between.
- **Plug-in limits:** fed every timeline sample, like the status and session summaries. Probe
  sends are matched when the summary is shown, from the kept test results and the limit calls.
- **Limit changes by others:** fed every timeline sample too. The probe's own calls are taken
  from `probe.calls` and every `sent_at` in the kept test records when the summary is shown.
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
    - url: /head_probe/headroom-probe-card.js?v=0.0.3
      type: module
  ```

## Results

Filled in on the real home from the probe reports of 2026-12-14 (11:01 and 11:18), a later Q2
check and two diagnostics downloads (after a restart, and about 12:35 after a full hour). Home Assistant version: 2026.12.2 (Home
Assistant OS). Easee integration version: 2026.11.0 (pyeasee 0.8.22).
Chargers found: Høyre (Easee Home, charger_id EHHY2EJK) and Venstre (Easee Home, EHFC2HHG).
The probe ran on Høyre.

| Q | Question | Answer |
| --- | --- | --- |
| Q1 | Can the integration call the Easee actions for a charger picked in setup, and how is that charger named in the call? | **Yes.** `easee.set_charger_dynamic_limit` accepted all three forms: `device_id` in the data, `target: {device_id}`, and `charger_id` (the Easee serial). Its listed fields are `current`, `device_id` and `time_to_live`. The probe uses `device_id`, which fits a device picked in setup. Q2 shows the charger applied the limit, not only that the call was accepted. |
| Q2 | Which Easee entities give status, power and the reported limit, and how fast do they update? | **Partly answered.** Status `sensor.hoyre_status`, power `sensor.hoyre_power` (kW), reported limit `sensor.hoyre_dynamic_charger_limit`. The reported limit changes 0.7 to 1.3 s after a set. A limit above the circuit rating is clamped: 32 A left the reported limit at 20 A, so no update came. Setting the value it already has gives no update either. Over about 1.5 hours status changed 34 times (every 19 s on average, gaps up to 417 s), power 12 times and current 18 times. Most Easee entities changed together in bursts, up to 129 s apart, even ones that rarely change (cost, LED strip, switches). That most likely means the entities go unavailable and come back; it is not yet confirmed. **Open:** whether a car was charging, the update rates while one charges, and whether the entities really flap to unavailable. |
| Q3 | How often do the meter entities update, and is the hour import entity usable as it is? | **Yes.** Import power (`sensor.ams_4010_p`, W) writes every 3.6 to 20.0 s, about 10 s on average (n=386). Hour import (`sensor.ams_4010_houruse`, kWh) writes every 3.6 to 20.2 s, about 11 s on average (n=352). Every write is a real change. **The hour entity resets 42 s after :00**: at 12:00:41 it went from 3.11 to 0.01 kWh, so for 42 s it still shows the last hour plus the new hour's first seconds. Headroom's control logic now waits for that reset however late it comes, using integrated power until then, and keeps the energy from before the reset (scenario `late_hour_reset`). For the hour 11 to 12 it reported 3.11 kWh against 2.85 kWh integrated; the restart gap (about 0.21 kWh) and the 42 s overlap (about 0.04 kWh) explain the difference, so integration agrees with the meter to about 0.01 kWh. Both entities were briefly unavailable around the restart. |
| Q4 | Does a setup flow with entity pickers filtered by unit work as planned? | **Yes, with a workaround.** The entity selector has no unit filter. The power picker filters on device class power and checks the unit on submit. One sensor in W/kW without that device class is hidden (`sensor.hovden_power`). The hour picker offers a computed list of Wh/kWh sensors. The device picker filtered to the Easee integration offers both chargers. The counts differed between runs (78 then 8 power sensors offered, 1 then 0 with a wrong unit), so they are not a reliable figure. |
| Q5 | Which Home Assistant mechanism lets chargers, cars and loads be added and removed without a restart? | **Yes.** Config subentries. Adding a charger (Venstre), a car and a load, and deleting the car, all took effect in place without a reload or restart (0.1 to 2.5 ms). |
| Q6 | How is state stored so that it survives a restart? | **Yes.** `helpers.storage.Store` with the key `head_probe.<entry_id>`. After a restart the store loaded in 21 ms, and the hour total (1.03 kWh) came back for the same clock hour, 215 s after the last save. The stored initial limit and card count survived too. |
| Q7 | Can the control step run every 10 seconds, and on every meter update, without slowing Home Assistant? | **Yes.** Over about 1.5 hours: 1139 steps (393 timer, 740 meter change), calculation 0.13 ms at most, 2.3 ms at most with entity writes. The 10 s timer drifts 2.1 ms at most. Event loop lag averaged 1.0 ms with rare spikes up to 414 ms (n=3930); the step's own time rules it out as the cause, so other integrations are the likely source. |
| Q8 | Can the integration serve a one-line test card and register it by itself, so it shows up in the card picker? | **Mostly yes.** The card is served at `/head_probe/headroom-probe-card.js`, and the integration created the dashboard resource itself (dashboards in storage mode); after the restart it found it already registered. The card rendered in a browser 5 times. **Open:** check by eye that it shows in the card picker. |

### Charger setup found

Seen in the Easee entity attributes. These bear on open questions in the requirements.

- Høyre and Venstre share one circuit, 522981, rated 20 A; the site is rated 40 A. Both chargers together draw at most 20 A per phase, and the circuit dynamic limit (safety net and phase switching) acts on both at once.
- Høyre's phase mode is auto (`config_phaseMode` 2).
- Smart charging is on (`switch.hoyre_smart_charging`) and the operator is Tibber (`sensor.hoyre_operator`). The initial dynamic limit was 20 A.
- The integration disables several useful entities by default: reason for no current, output limit, current, phase mode, voltage and max charger limit. No circuit-limit entity sits on the charger device.
- A circuit dynamic limit set with a time to live did not appear to reset. Not settled: the time to live unit, how the circuit limit was read, and whether Tibber set it again are all unknown.
