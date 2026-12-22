# Requirements: simple power-limit addon for Home Assistant

Dec 13, 2026 · @Thomas Jäger

## Purpose and scope

The addon keeps the home's grid import in every clock hour under a tariff limit. It does this by throttling chargers, switching off chosen loads and turning down thermostats, while still getting each car charged by its deadline. It is named Headroom and is installed through HACS as a custom integration.

Version 1 supports exactly four device types:

- **Meter:** an amsleser.no type AMS reader.
- **Chargers:** one or more chargers: Easee chargers through the Easee integration, or any charger whose current is a writable number entity (G1).
- **Loads:** any Home Assistant switch entity.
- **Thermostats:** any Home Assistant climate entity in heating mode.

Two goals shape every requirement below:

- **Simple to run.** Setup happens in the Home Assistant UI with no YAML, and a working install needs only a meter, an hour budget and one charger.
- **Easy to extend.** The control logic sees only readings and commands. Each charger type turns its entities into readings and the commands into actions, so another charger type is added without touching the control logic (G1).

## Terms

| Term | Meaning |
| --- | --- |
| Hour budget | The most energy, in kWh, the home may import from the grid in one clock hour. |
| Tariff step | One band of the grid company's capacity charge, for example 5–10 kWh per hour. |
| Projected hour use | Energy imported so far this hour, plus current power multiplied by the time left in the hour. |
| Headroom | Hour budget minus safety margin minus projected hour use. Positive means there is room to add load. |
| Charger | One Easee charging point that the addon may start, pause and set a current limit on. |
| Car | The vehicle expected at a charger, with a battery size and a state of charge. |
| Assumed state of charge | A battery level the user types in or the addon estimates, used when the car reports nothing. |
| Sheddable load | A switch the addon may turn off to free up headroom, and turns back on afterwards. |
| Thermostat | A climate entity whose target temperature the addon may lower to free up headroom, and restores afterwards. |

## Meter input

The addon reads the meter through the Home Assistant entities that the amsleser.no reader creates over MQTT. It does not talk to the reader directly.

- **M1 (must)** Every meter value is a Home Assistant entity that the user picks during setup. Any sensor with the right unit works, so the addon is not tied to one reader.
- **M2 (must)** Two values are required: active import power in W, and energy imported so far this clock hour in kWh. An hour value above 100 kWh is some other total, such as the meter's lifetime import: setup refuses it and the addon never trusts it, adding up power instead (real home, 2026-12-15: Accumulated active import was picked, as it has the same unit and device class as Current hour used).
- **M3 (must)** When the reader gives no value for this hour's import, the addon builds it by summing import power over time. The meter's own cumulative counter is not enough, because Norwegian meters update it only once an hour.
- **M4 (should)** Two more entities are optional: current active month threshold, and maximum hour this month. The reader's MQTT payload lists both, together with consumption this hour ([amsleser.no wiki](https://wiki.amsleser.no/en/api/mqtt)). On the installed reader the month maximum entity is the average of the month's three peaks, not the highest single hour, and the three peaks are entities of their own; see the answered open question below.
- **M5 (must)** The meter counts as lost when no new power value has arrived for 120 seconds. The addon then enters safe mode, described under control behaviour. An unusable value, such as unavailable, counts as no new value: the last usable one is held until it is 120 seconds old (real home, 2026-12-15: the reader's power went unavailable for about 20 s every few hours, and each time the chargers dropped to their minimum). The limit was 60 seconds until 2026-12-16, when the reader's link dropped out for 60 to 90 seconds several times a night.
- **M6 (must)** Hour boundaries follow the Home Assistant clock. The safety margin covers the few seconds the meter's own clock may differ.
  - The meter's hour counter resets only near the start of an hour (the real home's reader resets about 42 s late). A counter that steps back later than 5 minutes into the hour has not reset: the higher value stands. On 2026-12-15 at 22:51 the reader dropped out and its counter went from 7.91 to 7.88 kWh; taken as a reset, the hour counted 7.91 twice, showed 16 kWh against 10, and both chargers were paused for the rest of the hour.
- **M7 (must)** Only import counts. Export and solar production are ignored in version 1.

## Hour budget and tariff threshold

The hour budget is a fixed kWh value by default. In dynamic mode it rises to the top of the tariff step the month has already landed in.

- **B1 (must)** The budget is measured in kWh per clock hour. The window length is one constant in the code, so a 15-minute window can be added later.
- **B2 (must)** Static mode is the default. The user sets one hour budget, and it can be changed at any time through an entity. The month's peaks, three-peak average and tariff step are still worked out and shown in static mode; only the budget ignores them.
- **B3 (must)** A safety margin, default 0.3 kWh, is subtracted from the budget before any comparison.
- **B4 (must)** The tariff steps are a list of upper limits the user can edit. The default list is 2, 5, 10, 15, 20 and 25 kWh.
- **B5 (must)** In dynamic mode the effective budget is the upper limit of the month's current step, capped so that an hour at the budget cannot lift the three-peak average out of that step: at most three times the limit minus the two highest peaks on other days. It is never lower than the static budget.
- **B6 (must)** The month's current step comes from the threshold entity when one is picked, and the peaks from the reader's three month peak entities when they are picked. Otherwise the addon works both out from its own stored hourly totals. The reader's month values are ignored in the first hour of a month, since they may lag the new month as the hour counter lags the hour.
- **B7 (must)** The addon's own calculation uses the average of the three highest hours on three different days in the month. This matches how Norwegian grid companies set the charge ([ad-ElectricalManagement README](https://github.com/Pythm/ad-ElectricalManagement)). Days with no data yet count as zero, so the average is the lowest the month's final average can be.
- **B8 (must)** The addon never goes over the static budget on purpose to reach a higher step. The budget rises only after the month is already in that step. When the addon has not seen every hour of the month and has no peak entities, it stays at the static budget, since a peak may be missing.
- **B9 (should)** The user can set a ceiling that the dynamic budget never passes.
- **B10 (must)** At the start of a new month the effective budget returns to the static budget.

Example: the static budget is 5 kWh. A cold week pushes the month's three-peak average to 6.1 kWh, which is the 5–10 step. From then on the effective budget is up to 10 kWh until the month ends.

Example of the cap: the day peaks so far are 15, 3 and 3 kWh, an average of 7 and the 5–10 step. Today may reach 3 × 10 − 15 − 3 = 12 kWh, so the full 10 kWh applies. After a 10 kWh day the next may reach only 3 × 10 − 15 − 10 = 5 kWh, and the month's average ends at 10, still in its step. On the real home (peaks 15.64, 15.55 and 13.50 kWh, threshold 15) the budget is 45 − 15.64 − 15.55 = 13.81 kWh, not 15.

## Chargers

Each charger has its own settings, and the chargers share the available headroom in priority order. Its type (G1) decides the first few settings; the rest are the same for every type.

| Setting per charger | Values | Default |
| --- | --- | --- |
| Charger type | Easee or generic (G1) | Chosen first |
| Easee charger | Device from the Easee integration (Easee type) | Required |
| Current limit entity | `number` or `input_number` in A (generic type) | Required |
| Charging switch | `switch` or `input_boolean`, on while charging is allowed (generic type) | None |
| Status entity | Sensor showing connected, charging, paused or done | Required (Easee), none (generic) |
| Power entity | Sensor in W or kW | Required |
| Phase mode | 1 phase, 3 phase or switchable (switchable: Easee only) | 3 phase |
| Electrical system | TN (230 V to neutral, 400 V between phases) or IT (230 V between phases) | TN |
| Minimum current | 6–32 A | 6 A |
| Maximum current | 6–32 A | 16 A |
| Priority | 1 is highest | Order added |
| Linked car | One car, or none | None |
| Control mode | Full control or limits only | Full control |

- **C1 (must)** The addon handles one or more chargers. Chargers are added and removed in the UI without a restart.
- **C2 (must)** The addon controls an Easee charger only through the actions of the Easee integration ([easee\_hass](https://github.com/nordicopen/easee_hass)).
- **C3 (must)** The current for an Easee charger is set with `easee.set_charger_dynamic_limit`.
- **C4 (must)** The addon never calls `easee.set_charger_max_limit` or `easee.set_circuit_max_limit`. The integration labels both with a caution against automated use.
- **C5 (must)** An Easee charger is paused and resumed with `easee.action_command`.
  - Easee pauses by setting the charger dynamic limit to 0 A, and resumes by setting it to 32 A, not to the value it had (probe 0.0.4, 2026-12-14). A limit sent before the resume is overwritten, but one sent straight after it holds: the reported limit showed 32 A for 0.07 s and then the addon's value, which stayed (probe 0.0.6, 2026-12-14). So the addon sends the resume and then its limit in the same step, as a reduction that goes out at once (U3). If the charger still reports 32 A at the next step, the limit goes again, also at once. Right after a resume the reported limit can read 32 A while the charger already holds the addon's value. After a pause or resume the limit last sent no longer stands, so sending it again is not a resend (U4), and the addon's own pauses and resumes are not counted as another service changing the limit (O11).
- **C6 (must)** Each charger has its own phase mode: 1 phase, 3 phase or switchable. The same car is assumed to use the same charger every time, so a car that cannot charge on 3 phases gets a charger set to 1 phase.
- **C7 (must)** The addon sets an Easee charger's phase mode once, at setup, with `easee.set_charger_phase_mode`. It does not change the phase mode afterwards.
- **C8 (must)** A switchable charger is moved between 1 and 3 phases through the circuit dynamic limit. Setting phase 3 to 0 A stops 3 phase charging ([Easee docs](https://developer.easee.com/docs/load-balancing)). The charger runs on 3 phases while there is room for its minimum current on 3 phases, and drops to 1 phase before it is paused. The circuit limit acts on every charger on the circuit, so a circuit switches as one: it drops to 1 phase only when none of its chargers keeps its minimum on 3 phases, and all chargers on a circuit must be switchable, or none.
- **C9 (must)** A switchable charger returns to 3 phases only after headroom has covered its 3 phase minimum for 5 minutes.
- **C10 (must)** A charger changes phase at most once every 10 minutes. This limits the addon's own switching. Turning the master switch off or excluding a charger lets go of its circuit at once, back on 3 phases (K8, C18); after control is taken back, the next switch keeps the 10 minutes.
- **C11 (must)** Power per ampere follows the phase mode in use and the voltage setting: 230 W for 1 phase, 398 W for 3 phase at 230 V, and 693 W for 3 phase at 400 V. Where the charger reports its current, power against current shows the phases really in use, so a car that charges on 1 phase only counts 230 W per ampere even at a 3 phase charger.
- **C12 (must)** A charger is never set below its minimum current, which is 6 A unless the user raises it. When less is available, the charger is paused, or stopped as G4 sets out for one that cannot be paused.
- **C13 (must)** Headroom goes to the highest-priority charger that has a car needing energy, up to its maximum. What is left goes to the next one. Every charger that runs keeps its minimum first, so a lower-priority charger is paused only when even the higher-priority ones are down to their minimum, as the control order below sets out.
- **C14 (must)** When load must come down, the lowest-priority charger is reduced first.
- **C15 (must)** Chargers with equal priority split the headroom evenly.
- **C16 (must)** A charger with no car connected, or a car that has stopped drawing, gets no share. A car drawing less than offered is counted at its real draw after 2 minutes. A car that is done or at its target (S7, S9) and draws nothing gets no share even when the charger calls it waiting again, until it draws power (real home, 2026-12-18: Easee turned the full Tesla's completed into awaiting start, and the room kept for it shed the dehumidifier and cut the other charger to 6 A).
- **C17 (must)** A paused charger stays paused for at least 5 minutes. How often limits are sent is set out under charger updates.
- **C18 (must)** Each charger has two overrides. Charge now ignores the plan but still respects the hour budget. Excluded makes the addon leave the charger alone and count its draw as ordinary house load.
  - Charge now skips the not-before time (S12) and puts the charger first in the control order, ahead even of cars at risk, so it is reduced only after loads and thermostats are shed. It turns itself off when the cable is unplugged. It does not apply in limits-only mode (O8).
  - When a charger is excluded, the addon resumes it if it paused it and sets its limit to its maximum, once. If every charger on its circuit is excluded, the circuit limit goes to the circuit rating on all 3 phases with no time to live, so the circuit does not fall to the offline limit. On a shared circuit, what an excluded charger draws is taken off the rating the others share, and the circuit is not held on 1 phase.
- **C19 (should)** The addon warns once when Easee's smart charging is on for a charger in full control, and again if it is turned off and on. The warning says to turn it off in the Easee or Tibber app, or to set the charger to limits only. The addon never turns it off itself. Charge plans are not visible in Home Assistant, so they are not covered.
  - On the real home, 2026-12-15, Venstre had smart charging on in full control and offered the Tesla 0 A all night; the addon said nothing until the deadline was lost (see S13).
- **C20 (should)** At setup the addon offers to set a safe fallback current with `easee.set_circuit_offline_limit`. The charger uses it when it loses contact.
- **C21 (must)** Chargers on one Easee circuit together get no more than the circuit's rated current, since Easee clamps them to it and the rest of the headroom would go unused.
- **C22 (must)** When the chargers' shared circuit (C21), not the headroom, is what runs out, its current goes first to the chargers that get the most power from each ampere: a 3 phase charger before a 1 phase one. Chargers alike in that still split evenly.
  - On the real home, 2026-12-15, a 1 phase car got 14 A and a 3 phase car 6 A of their 20 A circuit, 7.3 kW in all, while 57 kW of headroom was left; 6 A and 14 A would have given about 11 kW. Easee caps the two at 20 A together either way (probe 0.0.6).
- **C23 (must)** On a shared circuit, a charger whose car is done is held at its minimum current, and that minimum is not shared out to the others. Easee keeps a charger's share of the circuit up to its dynamic limit even when its car is done.
  - On the real home, 2026-12-16, Høyre's Leaf finished at 00:59 with Høyre's limit at 20 A. Easee kept Høyre's output limit at 20 A, the whole circuit, all night, and gave Venstre 0 A, so the Tesla could not start. When Høyre's share dropped at 06:45:19, Venstre got 20 A one second later and the Tesla started charging.

## Charger types

- **G1 (must)** Each charger has a type, chosen when it is added: Easee, or generic. The type decides how the charger is read and controlled and what it can do; the control logic is the same for every type. A charger added before types existed is an Easee charger, with no change to its settings.
- **G2 (must)** A generic charger's current is set by writing its current limit entity, a `number` or `input_number` in A, with `set_value`. If it has a charging switch, the addon pauses it by turning the switch off and resumes it by turning it on. A pause or resume leaves the limit as it is, so a limit follows a resume only when it has to change. At setup the limit entity must report A, and the charger's minimum and maximum current must lie within its range.
- **G3 (must)** A generic charger is read from its limit entity (the reported limit; the charger is unavailable while the entity is), its power entity and an optional status entity. A status sensor's state is matched against common words, OCPP's states among them: disconnected, charging, completed, error and the like. Any other word, and the words for a car that is plugged in, count as charging while the charger draws at least 100 W. A binary sensor is off while no car is plugged in. With no status entity the charger is charging while it draws power and connected otherwise, so the addon cannot see the cable being unplugged and a linked car's session does not end.
- **G4 (must)** When less than a charger's minimum is available, the addon pauses it if it can: full control and a way to pause. Otherwise it sets 0 A, if a 0 A limit stops the charger (limits-only mode, or a generic charger whose limit entity goes down to 0 A), and counts the charger as paused, as in O6 and O7. A charger that can do neither holds its minimum current and counts as nothing more to reduce (control order, step 5). A charger that cannot be paused has no not-before time (S12).
- **G5 (must)** A generic charger has no circuit limit: no safety net (U6 to U10), no offline limit (U7), no phase switching (C8) and no phase mode setting (C7). Its phase mode is 1 or 3 phase, and it is on no shared circuit. If the addon stops, the charger keeps the last limit written.

## Charger updates and loss of contact

The addon sends a limit to a charger only when the value must change, and it uses Easee's time to live so chargers fall to a safe current when contact is lost.

Easee's two dynamic limits behave differently when their time to live runs out. Time to live is given in minutes, and 0 means no expiry.

| Limit | Action | When time to live runs out | Also reset by |
| --- | --- | --- | --- |
| Charger dynamic limit | `easee.set_charger_dynamic_limit` | The limit is cleared, so the charger may draw more ([Easee API](https://developer.easee.com/reference/charger_setdynamicchargercurrent)) | Charger reboot, cable unplugged |
| Circuit dynamic limit | `easee.set_circuit_dynamic_limit` | The circuit falls back to its offline limit ([Easee docs](https://developer.easee.com/docs/load-balancing)) | Charger restart, which sets 40 A on Easee Home |

Only the circuit limit gives a safe result on expiry. Easee recommends pairing its time to live with the offline limit, for the case where the internet connection is lost or the balancing service stops.

- **U1 (must)** A limit is sent only when its whole-ampere value differs from the limit the charger reports. Easee rounds limits down to whole amperes.
- **U2 (must)** A setting gives the minimum time between updates to one charger. The default is 30 seconds.
- **U3 (must)** One exception applies. A reduction needed to stay under the hour budget is sent at once.
- **U4 (must)** After sending, the addon reads back the limit the charger reports. It sends again only when the value is still wrong after 30 seconds, and at most 3 times.
- **U5 (must)** The charger dynamic limit carries the control and is sent with no time to live. An expired charger limit would be cleared and let the charger draw more.
- **U6 (must)** The circuit dynamic limit is the safety net and also selects the phases of a switchable charger. The addon sets it for each phase with a time to live, default 15 minutes, and renews it before it runs out. It is renewed 5 minutes before it runs out, or after two thirds of a time to live shorter than 15 minutes. While Home Assistant restarts nothing renews it, so a time to live shorter than the restart lets the chargers fall to the offline limit until the addon is back; the addon then sends it again at its first step.
- **U7 (must)** The offline limit is set once at setup to the safe current, default the charger's minimum. When the addon stops renewing, the circuit drops to this value by itself.
  - easee_hass 2026.11.0 cannot set it: its `set_circuit_offline_limit` handler calls `check_charger_current` without the `time_to_live` argument that function requires, so the action fails with a TypeError whatever data is sent (found on the real home and in easee_hass's source, 2026-12-15; also on its master branch). Until easee_hass is fixed the circuit keeps the offline limit it already has, which can be set in the Easee app.
- **U8 (must)** Renewing the time to live is the only update sent when no value has changed.
- **U9 (must)** The addon sends its limits again after a charger restart and when a cable is plugged in, since both reset them.
- **U10 (must)** The safety net can be turned off. Chargers then keep their last limit when contact is lost. A switchable circuit still gets its phases from the circuit limit, sent with no time to live.
- **U11 (should)** The addon shows how many updates it has sent to each charger in the last hour.

## Limits-only mode

In limits-only mode the addon caps a charger's current and does nothing else to it. Another service, such as Tibber, decides when charging starts and stops.

- **O1 (must)** Control mode is a setting per charger: full control, which is the default, or limits only.
- **O2 (must)** In limits-only mode the addon never sends pause, resume, start or stop to the charger.
- **O3 (must)** The addon still sets the charger dynamic limit. It still uses the circuit dynamic limit for the safety net and for phase switching.
- **O4 (must)** While a car is connected but not charging, the charger holds its minimum current as a standing limit. Charging started by the other service then begins low, and the addon raises the limit as headroom allows.
  - A car counts as not charging only after 2 minutes, as in full control (C16). Høyre's car often stopped for about 6 seconds and started again by itself, at times right when its output limit rose (probe 0.0.6, 2026-12-14); lowering the limit to the minimum each time would cost a minute or more of charging.
  - The standing limit only ever lowers the limit. A limit below the minimum that the addon did not set is the other service stopping the charger, and the addon leaves it alone until that service raises it: on the real home, something set both chargers to 4 A a few seconds after plug-in, which stopped charging, and to 20 A about 20 seconds later, which started it (probe 0.0.4, 2026-12-14). Raising 4 A to the minimum would start charging against that service's plan. The same goes when that service changes the addon's 0 A (O6): it has taken over again.
- **O5 (must)** The addon sees from the status and power entities that charging has started or stopped. A charger that has stopped gets no share of the headroom.
- **O6 (must)** When even the minimum current is too much for the budget, the addon sets the charger limit to 0 A. This stops charging without a pause command, and comes only after loads and thermostats are shed.
- **O7 (must)** A 0 A limit stays for at least 5 minutes, like a pause. The limit then returns to the minimum current as soon as there is room for it.
- **O8 (must)** Not-before time and charge now do not apply to the charger. Deadline status is still worked out, and an at-risk car still moves ahead when limits are shared.
- **O9 (must)** The addon does not warn about smart charging or charge plans on the charger, and never turns them off.
- **O10 (must)** In full control, no other service may set the dynamic limits on a managed charger. In limits-only mode the other service starts and stops charging with them, and the addon caps what it sets: a raise is capped again, every time.
  - Tibber's smart charging on the real home stops a charger with 4 A and starts it with a higher limit, and keeps a charger at 4 A until its planned hours (2026-12-15). Users let it decide when to charge for its grid rewards, and leave the budget to the addon.
  - On the real home, with Tibber as operator and smart charging on, something did set the dynamic limits at plug-in (4 A, then 20 A; see O4). So smart charging also sets them, or Tibber does without Pulse. A charger in full control needs smart charging off (C19); one where that service should decide when to charge needs limits-only mode.
- **O11 (should)** In full control, when the reported limit keeps differing from the one the addon sent, the addon reports that another service is changing the limit. In limits-only mode such changes are expected and not reported; they are still logged (O12).
  - It counts a change when the charger had reported the addon's limit and then reports another while the addon sent nothing new. Three in an hour, or giving up on re-sending (U4), notify the user once, until the limit matches again.
  - Sending a limit again after the charger had reported it and someone changed it is not a resend (U4). Before 2026-12-15 it was, so a fourth raise by Tibber left the charger at Tibber's limit.
- **O12 (should)** The addon keeps a log of the changes to a charger's dynamic limit that it did not make: the time, the old and new reported value, the limit the addon had sent, the charger's status, and how long after the addon's last command to that charger, and which command it was. A change the addon's own command explains is left out: within 30 seconds of it, the value it sent, or 0 A after a pause or 32 A after a resume (C5). The log keeps the last 50 changes per charger, survives a restart (N3), and is shown in the diagnostics and on the status card (step 3), so another service that sets the limit (O10) can be found without the probe. It covers chargers in both modes while the addon manages them, not excluded ones or while the master switch is off.

## Cars and state of charge

A car linked to a charger gives the addon a battery level and a deadline. From these it works out how much energy is needed and whether the car will be ready in time.

| Setting per car | Values | Default |
| --- | --- | --- |
| Battery capacity | kWh | Required |
| State of charge entity | Any sensor in %, or none | None |
| Assumed state of charge at plug-in | 0–100 % | 40 % |
| Target charge | 50–100 % | 80 % |
| Ready by | Time of day | 07:00 |
| Charging efficiency | 70–100 % | 90 % |

- **S1 (must)** A car is optional. A charger with no linked car charges whenever there is headroom and has no plan.
- **S2 (must)** With a state of charge entity, the addon uses its value while it is fresh. Fresh means updated within the last 6 hours.
- **S3 (must)** Without a fresh value, the addon uses the assumed state of charge. This covers cars that are offline or have no integration.
- **S4 (must)** The assumed value is an entity. The user or an automation can set it at any time.
- **S5 (must)** During a session the addon moves the assumed value up as energy is delivered, using the charger's energy reading, the efficiency and the battery capacity.
  - The energy delivered is the charger's power added up over time; the session energy reading counts only when it is higher. On the real home it lagged by many minutes: one charger's stayed at 0 through 13 minutes of charging, the other's updated once after 9 minutes (probe 0.0.4, 2026-12-14).
- **S6 (must)** A fresh real value always replaces the assumed one.
- **S7 (must)** An assumed value never ends a session. The car decides when it is full, so a wrong guess cannot leave it undercharged. When the charger reports the car done, nothing more is needed this session and its deadline is met, whatever the assumed value says, until the car is unplugged or draws power again, even if the charger's status changes back (real home, 2026-12-16: Tibber's 4 A turned Easee's completed into awaiting start, and the finished Leaf was reported as missing its target); the value itself is left as it is (real home, 2026-12-15: Easee reported completed while the card showed 50 % assumed and At risk).
- **S8 (must)** Energy needed is the gap between target and current charge, times capacity, divided by efficiency.
- **S9 (must)** Every minute the addon compares the energy still needed with what the charger can deliver before the ready-by time. The result is on track, at risk or will miss. Will miss means even the maximum current is not enough; at risk means the minimum current is not enough, so the car needs more than the smallest share. An at-risk car returns to on track only once the minimum would deliver 10 % more than it needs. Once a real charge level has reached the target in a session, the car counts as at target until it falls more than 3 percentage points below it or the target changes, so a small drop before leaving, such as from preheating, is not a miss (real home, 2026-12-15: the Tesla fell from 80 % to 79 % and was reported as missing 80 %).
- **S10 (must)** A car that is at risk moves ahead of cars that are on track, whatever their configured priority. This rule can be turned off.
- **S11 (must)** The addon shows the estimated finish time for each car and notifies the user once when a car will miss its deadline. The finish time is an attribute of the car's energy needed, not a sensor of its own: it moves whenever a charger's current changes, and Home Assistant lists every change of a timestamp sensor in Activity (about 3,000 entries on the real home's night of 2026-12-16).
- **S12 (should)** A car can have a not-before time, so charging waits until evening or night.
- **S13 (must)** When a car that needs energy has been connected for 15 minutes to a charger in full control, the addon has not paused it, and it draws nothing, the addon notifies the user once, with the energy still needed, the ready-by time, and the charger's own reason for offering no current when it gives one. Charging starts the 15 minutes again. In limits-only mode another service holding the car back is expected, so there is no notice.
  - On the real home, 2026-12-15, Venstre offered the Tesla 0 A from 23:35 (Easee: "limited by charger max limit") while the addon allowed up to 20 A. The will-miss notice (S11) came only at 05:49, when 20 A could no longer reach 80 % by 07:00; this one would have come at 23:50.

## Sheddable loads

Any switch entity can be registered as a load. The addon turns it off when the projected hour use passes the budget, and turns it back on when there is room.

| Setting per load | Values | Default |
| --- | --- | --- |
| Switch entity | Any switch | Required |
| Rated power | W | Required |
| Power entity | Sensor in W, or none | None |
| Shed order | 1 is shed first | Order added |
| Minimum off time | Minutes | 5 |
| Maximum off time | Minutes | 60 |
| Minimum on time | Minutes | 15 |

- **L1 (must)** The addon handles any number of loads, including none.
- **L2 (must)** A load is shed only when it is on. With a power entity, it must also be drawing power, since an idle load frees nothing.
- **L3 (must)** Loads are shed in shed order and restored in the reverse order.
- **L4 (must)** A load is restored only when headroom covers its power plus the safety margin, so it does not trip the limit again.
- **L5 (must)** A load that reaches its maximum off time is turned on and protected for its minimum on time. Chargers are reduced further instead.
- **L6 (must)** The addon turns on only the loads it turned off itself. A switch the user turned off stays off.
- **L7 (must)** When the user turns a shed load back on by hand, the addon leaves it alone for the rest of the hour.
- **L8 (must)** The list of shed loads survives a restart, so nothing is left off by accident.
- **L9 (must)** An unavailable switch is skipped and reported.

## Thermostats

Any climate entity in heating mode can be registered as a thermostat. The addon lowers its target temperature to free up headroom, and puts the original target back when there is room.

| Setting per thermostat | Values | Default |
| --- | --- | --- |
| Climate entity | Any climate entity | Required |
| Rated power | W | Required |
| Power entity | Sensor in W, or none | None |
| Shed order | 1 is turned down first | Order added |
| Turn down by | 1–10 °C | 3 °C |
| Setback temperature | °C, or none | None |
| Lowest room temperature | °C | 16 °C |
| Maximum time turned down | Minutes | 60 |
| Minimum time at normal target | Minutes | 15 |

- **T1 (must)** The addon handles any number of thermostats, including none.
- **T2 (must)** Turning down means lowering the target temperature by the set number of degrees, or to the setback temperature when one is set. The addon never switches the thermostat off or changes its mode.
- **T3 (must)** The addon stores the target it found and restores exactly that value.
- **T4 (must)** A thermostat is turned down only while it is heating. The addon reads this from the power entity, or from the heating state the climate entity reports.
- **T5 (must)** Thermostats and sheddable loads share one shed order, so the user ranks both kinds in a single list.
- **T6 (must)** A thermostat is restored only when headroom covers its rated power plus the safety margin.
- **T7 (must)** When the room falls below the lowest room temperature, the thermostat is restored and protected for its minimum time at normal target.
- **T8 (must)** A thermostat that reaches its maximum time turned down is restored in the same way. Chargers are reduced further instead.
- **T9 (must)** When the user changes the target on a turned-down thermostat, that value stands and the addon leaves the thermostat alone for the rest of the hour.
- **T10 (must)** Stored targets survive a restart, so no room is left cold by accident.
- **T11 (must)** A thermostat that is off, unavailable or in a mode other than heating is skipped.

## Control behaviour

Every 10 seconds the addon compares projected hour use with the budget and takes the smallest action that brings it back under.

When projected use is over the budget, it works down this list until the projection fits:

1. Lower the current on chargers whose cars are on track, lowest priority first, down to each minimum. Switchable chargers then drop to 1 phase.
2. Turn off sheddable loads and turn down thermostats in shed order.
3. Lower the current on chargers whose cars are at risk, then drop switchable ones to 1 phase.
4. Pause chargers in full control mode and set limits-only chargers to 0 A, lowest priority first.
5. Notify the user that nothing more can be reduced, at most once an hour.

When there is headroom, it works down this list:

1. Resume chargers the addon paused and lift its 0 A limits, highest priority first.
2. Raise the current on chargers whose cars are at risk.
3. Turn sheddable loads back on and restore thermostats.
4. Raise the current on the remaining chargers by priority.

- **K1 (must)** Projected hour use is the energy imported so far this hour, plus current import power times the time left.
- **K2 (must)** House load that the addon does not control is taken as it is. It is the meter power minus the chargers, the registered loads and the thermostats, as they drew when that meter value was read. The meter reports every 10 s or so and the chargers and switches as they change, so a draw that changed after the meter's sample is not set against it: the draw from before the change is. Which came first is told by the entities' own times (when the meter value was reported, when each power entity, switch or thermostat action last changed), and, for a draw with no time, by which step first saw each (real home: at 22:00 on 2026-12-17 a charger read 0 W six seconds before the meter dropped; at 20:37 on 2026-12-18 Headroom first saw the meter's last sample with the car in it a second after the charger read 0 W. Both times the car's 7 to 9 kW counted as house load for a step and the charger was paused for nothing).
- **K3 (must)** A reduction is sent as soon as a meter value shows the projection over budget, without waiting for the next cycle.
- **K4 (must)** An increase needs headroom that has stayed positive for 60 seconds. Changes are in whole amperes.
- **K5 (should)** Charger current is not raised in the last 5 minutes of an hour. This avoids a spike that the next hour must cut at once.
- **K6 (must)** Safe mode starts when the meter is lost. Chargers drop to a fallback current, default their minimum, and loads and thermostats stay as they are. After a start, the meter's first value is waited for up to the same timeout, and nothing is decided until it comes (real home, 2026-12-17: Headroom stepped before the reader was back from a restart and went into safe mode at once).
- **K7 (must)** A charger that stops answering is counted as house load at its last known draw until it returns.
- **K8 (must)** A master switch turns the addon off. Shed loads are turned back on, thermostats are restored and chargers get their maximum current.
  - Chargers the addon paused are resumed, and every circuit limit goes to the circuit rating on all 3 phases with no time to live, so nothing falls to the offline limit while the addon is off. The offline limit itself stays set. The hour totals and month peaks are still counted. When the switch is turned on again, the safety net and the charger limits are sent again at the next step.
- **K9 (must)** A setting moves load shedding from step 2 to after step 4, for homes that prefer pausing a car to losing a load.

## Configuration and entities

All setup happens in the Home Assistant UI, and every input the addon needs is an entity the user picks.

| Global setting | Values | Default |
| --- | --- | --- |
| Import power entity | Sensor in W or kW | Required |
| Hour import entity | Sensor in kWh, or none | None |
| Month threshold entity | Sensor in kWh, or none | None |
| Month peak entities | Up to three sensors in kWh, or none | None |
| Budget mode | Static or dynamic | Static |
| Hour budget | kWh | Required |
| Safety margin | kWh | 0.3 |
| Tariff steps | List of kWh limits | 2, 5, 10, 15, 20, 25 |
| Dynamic budget ceiling | kWh, or none | None |
| Notification target | Notify service, or none | None |

- **E1 (must)** The addon installs as a HACS custom integration and is set up through a config flow. No YAML is needed.
- **E2 (must)** Chargers, cars, loads and thermostats are added, edited and removed from the integration's page.
- **E3 (must)** Entity pickers filter by unit and device class, so only sensors that fit are offered.
- **E4 (must)** Settings a user changes often are entities, so dashboards and automations can set them. These are hour budget, budget mode, charger priority, charge now, target charge, ready by and assumed state of charge.
- **E5 (must)** The shed order of every load and thermostat is seen and changed on one screen, by dragging them into order, and every charger's priority on another, as one number each so that chargers can share a priority (C15). Both screens are under the integration's Configure, beside the global settings. Saving them reloads the addon once, and a priority set there replaces one set through its entity (E4). With several loads and thermostats, opening each item to read or change its number gave no overview of the order.

The addon creates these entities:

- **For the home:** projected hour use, effective hour budget, headroom in kW, current tariff step, the month's three highest daily peaks, status, the last action with its reason, and the master switch.
- **For each charger:** allocated current and state, which is charging, limited, paused, waiting or done.
- **For each car:** state of charge in use and whether it is real or assumed, energy needed, estimated finish time and deadline status.
- **For each load:** whether the addon has shed it.
- **For each thermostat:** whether the addon has turned it down, and the target it will restore.

## Status card

Headroom includes one dashboard card that shows the state of the control at a glance. The card ships inside the integration, so there is no second component to install.

A mockup shows the card in a limiting hour and in a quiet hour, in light and dark theme: [Headroom status card](https://claude.ai/artifact/WYMmX3pANb1uR1zrs8stEC). The values in it are examples.

A Home Assistant card is a small JavaScript element that receives its settings and the live state, and draws itself ([custom card docs](https://developers.home-assistant.io/docs/frontend/custom-ui/custom-card)). An integration can carry such a card in its own folder and register it at startup, so the user never adds a resource by hand ([community guide](https://community.home-assistant.io/t/developer-guide-embedded-lovelace-card-in-a-home-assistant-integration/974909)).

- **D1 (must)** The card is part of the Headroom integration and registers itself when the integration starts.
- **D2 (must)** The card reads only entities that Headroom creates. Everything it shows can also be shown with Home Assistant's built-in cards.
- **D3 (must)** The top of the card shows this hour: energy used so far, projected use and the budget as one bar, with the time left in the hour.
- **D4 (must)** The card shows the status in one word: normal, limiting, shedding, over budget, safe mode or dry run.
- **D5 (must)** Each charger has one row: state, current limit, phases in use, the car's charge level, deadline status and expected finish.
- **D6 (must)** The card lists the loads that are shed and the thermostats that are turned down right now.
- **D7 (must)** The card shows the last action and its reason, in the same words as the log.
- **D8 (must)** The card follows the dashboard theme, light and dark, and fits a phone screen.
- **D9 (should)** The card has the master switch and a charge now button for each charger.
- **D10 (should)** The card appears in the dashboard's card picker and has a visual editor for its few settings.
- **D11 (must)** Dashboards kept in YAML cannot be registered to automatically. The user guide gives the one resource line they need.
- **D12 (should)** The user guide also gives an example dashboard built from built-in cards only, for anyone who prefers that.

## Non-functional requirements

- **N1 (must)** All logic runs inside Home Assistant. The addon has no cloud service of its own.
- **N2 (must)** A reduction command is sent within 15 seconds of the meter value that showed the projection over budget.
- **N3 (must)** Hourly totals, month peaks, shed loads, stored thermostat targets, assumed charge levels and overrides survive a restart. Control resumes within one cycle.
- **N4 (must)** Every action is logged with its reason in plain words. Example: "Garage reduced from 16 A to 10 A: projected 5.3 kWh against a budget of 5.0". A safety-net renewal that changes nothing does not become the last action, which would otherwise show it every few minutes, and once sent it is not added to the reason log either, where one every 10 minutes would push the real actions out: only the latest is kept, in the diagnostics. A renewal that fails is logged like any other action. Seen on the real home, 2026-12-22: renewals filled the 100 entries kept, so the log reached back about 14 hours.
- **N5 (must)** The control logic is separate from the Home Assistant code, so it can be tested against recorded meter data.
- **N6 (must)** The addon works with at least 4 chargers, 20 loads and 20 thermostats.
- **N7 (should)** The UI is available in English and Norwegian.
- **N8 (must)** A dry-run mode calculates and logs every action but sends nothing to chargers, loads or thermostats. Since nothing reaches them, each charger is read as if it had obeyed: its limit as the one last sent, and paused if the addon paused it. So an action is logged once, not sent again because the charger did not take it, and never taken for another service changing the limit. Real changes by others are still logged, from what the charger really reports (real home, 2026-12-15: Tibber's 4 A at plug-in was hidden behind Headroom's unsent limit). Setup actions are logged once too, not at every reload; what was really sent is kept apart, so turning dry run off sends them for real (real home, 2026-12-15).
- **N9 (must)** The budget window length is an advanced setting, in a collapsed section of the settings form, so tests against a real instance can use a window of 2 minutes. The safety net's timing shortens in step: a minute of the circuit time to live lasts the window divided by 60, so 2 s with a 2 minute window. The addon still sends 15 minutes; a stand-in charger told the same scale lets it run out after 30 s, renewed after 20 s. With the normal 60 minute window nothing changes.

## Out of scope for version 1

Version 1 leaves these out to stay simple:

- Scheduling by spot price.
- Charging from solar surplus, and any use of export.
- Protecting the main fuse per phase.
- Thermostats in cooling or automatic mode.
- Charger integrations other than Easee's. Other chargers are generic chargers (G1), with no safety net and no phase switching.
- Starting, stopping or setting limits in the car itself.
- Home batteries.

## Open questions

- [ ] Is `time_to_live` in the Easee integration given in minutes, as in Easee's API? One third-party guide treats it as seconds, so this needs a test on a real charger.
- [ ] Does the circuit fall back to the offline limit when Home Assistant stops but the charger stays online? Test by stopping the addon for longer than the time to live.
- [ ] Easee notes that a 6 A dynamic circuit current can make a charger switch to 1 phase, and suggests 7 A. Does this affect a charger kept at 6 A on 3 phases?
- [ ] Which phase mode must a switchable charger have for the phase 3 at 0 A method to work: 3 phase or auto?
- [ ] Does the car keep charging when the circuit limit moves a session between 1 and 3 phases?
- [ ] When two chargers share one Easee circuit, the circuit limit switches phases for both. Is that acceptable, and do the per-charger limits still decide the split?
  - **Partly answered (2026-12-14):** the user has seen one charger on 3 phases at 10 A and the other on 1 phase at 10 A on the same circuit, so chargers on one circuit can run on different phases (often a car that charges on 1 phase only). The addon reads the phases in use from power against current (C11). Phase 2 and 3 at 0 A in the circuit limit still act on the whole circuit, so for now a shared circuit switches as one (C8). The probe's phase switch test (0.0.4) records both chargers while the circuit switches; if Easee keeps one on 3 phases, C8 changes.
  - **Seen (probe 0.0.4, 2026-12-14):** with both cars charging, Easee gave each charger an output limit of 10 A, half the 20 A circuit, while their dynamic limits were 32 A and 20 A. When one paused, the other got 20 A about 40 seconds later. With one charger's dynamic limit lowered to 6 A, the other stayed at 10 A for at least 2.6 minutes, when the export was taken. If that holds when the split test finishes, Easee does not hand spare current on, and the addon cannot give one charger more than its half by lowering the other.
- [ ] easee_hass drops a circuit limit with no time to live when its cached values already match. With the safety net off, a circuit limit sent again after a charger restart (U9) may therefore not reach the charger. Is that a problem in practice? Test on the real chargers.
- [ ] What else sets the charger dynamic limit on the real home? With smart charging off, Høyre's reported limit changed from 32 A to 20 A (its value before a pause) 50 seconds after a resume, and neither the probe nor the user sent it (probe 0.0.7, 2026-12-14, about 19:54). It may be Tibber as operator, or Easee putting back the value from before the pause; an earlier run showed no such change within 83 seconds. In full control the addon sets its limit again and O11 reports repeated changes.
- [ ] Should the addon read back the circuit limit? easee_hass has a circuit limit sensor on the circuit's master charger, disabled by default.
- [ ] easee_hass raises an error, and sends nothing, when a charger dynamic limit with no time to live equals the value it already holds for the charger (found in its source, 2026-12-14). The addon only sends a limit that differs from the reported one (U1), but its cache and the reported value can differ for a moment, for example right after a call. The Home Assistant layer must treat this error as "already set", not as a failed call. Pyeasee also reports success on a server error, so only the read-back (U4) shows that a limit took effect. The probe's 0 A test (0.0.5) records both.
- [ ] Letting go of a circuit (K8, C18) sends its rating with no time to live. If easee_hass holds the same values from the last safety net, it may drop that call (see above), and the circuit then falls to the offline limit when the safety net runs out. Test on the real chargers; if it happens, the Home Assistant layer must make the call reach the charger, for example by sending a different value first.
  - **Partly answered (2026-12-14):** the two chargers on the real home, Høyre and Venstre, share one circuit rated 20 A. So both together draw at most 20 A per phase, a charger limit above 20 A is clamped to 20 A, and the circuit dynamic limit sets the safety net and the phases for both at once. Still open: whether the per-charger limits decide the split, which needs two cars charging at the same time.
  - **Answered (probe 0.0.6, 2026-12-14, smart charging off):** they do. With Høyre at 6 A, Venstre's output limit rose from 10 A to 14 A; with Venstre at 6 A, Høyre's rose to 14 A about 25 seconds later. With both cars charging and no lower limits, Easee shares the circuit evenly (10 A each). In an earlier run with smart charging still on, Venstre stayed at 10 A for 3 minutes with Høyre at 6 A.
- [x] Which amsleser.no values arrive as Home Assistant entities on the installed firmware: hour import, month threshold, month maximum?
  - **Answer (2026-12-14, Pow-K+ firmware v2.3.6):** all three do. Active import (W) updates about every 10 s and Current hour used (kWh) about every 12.5 s, so M3's summing of power is only a fallback. Tariff threshold (kWh) is the month threshold for B6; it showed 15.00 kWh. Month max (kWh) is the **average of the three month peaks**, not the highest hour: peaks 15.64, 13.50 and 15.55 kWh average to the 14.90 it showed. Current month peak 1, 2 and 3 are entities too, so the addon's own B7 calculation can be checked against them.
  - The reader also gives Tariff threshold 1 to 9 (Unknown: no step list set in the reader), per-phase currents and voltages, and prices, all out of scope for version 1. A stale duplicate "Current month peak 3" entity showed Unknown and should not be picked.
  - Phase voltages of about 237 V do not show whether the grid is 230 V IT or 400 V TN, which the line voltage setting (C11) needs.
  - **Answered (2026-12-15):** the real home is TN. Venstre drew 4,166 W at 6 A on 3 phases, 694 W per ampere, and the user confirmed TN. Both chargers had been set to 230 V, read as IT (398 W per ampere): the setting was labelled "Line voltage", which is the voltage between phases, and a TN home has 230 V per phase. It is now labelled as the electrical system, TN or IT, with each voltage spelled out, and TN is the default.
- [ ] Which tariff steps and peak rule does the local grid company use?
- [ ] Is the default reduction order right: slow down chargers, shed loads and thermostats, then pause chargers?
- [x] With no price logic, should a car start charging at plug-in, or wait for a not-before time by default?
  - **Decided (2026-12-14):** start at plug-in. Not-before (S12) is a per-car setting, off by default.
- [x] In safe mode, should chargers drop to minimum current or pause?
  - **Decided (2026-12-14):** minimum current, as K6 says.
- [x] Should the hour budget have a default value, or must the user always enter one?
  - **Decided (2026-12-14):** the user always enters it. The setup form has no default and lists the tariff steps as a hint, so a wrong budget is never applied silently.
- [x] Is turning a thermostat down by a number of degrees enough, or is a fixed setback temperature also needed?
  - **Decided (2026-12-14):** both. Each thermostat turns down by a number of degrees, or to a fixed setback temperature when one is set (T2).
- [x] Should the dynamic budget be the full upper limit of the step, even when an hour at that limit would lift the month into the next step?
  - **Decided (2026-12-14):** no. The budget is capped at three times the limit minus the two highest peaks on other days (B5).
- [x] How does the three-peak average count days early in the month, before there are three?
  - **Decided (2026-12-14):** missing days count as zero (B7).
- [ ] Does the reader's tariff threshold and month peaks reset at the start of a month, and how late? The addon ignores them for the first hour of a month; the probe can record the change on 1 January.
- [x] What does charge now do, and when does it end?
  - **Decided (2026-12-14):** it skips the not-before time and goes first in the control order, within the hour budget, and turns off when the cable is unplugged (C18).
- [x] When the master switch is off or a charger is excluded, how does the addon let go of the circuit?
  - **Decided (2026-12-14):** it sends the circuit rating on all 3 phases with no time to live, and the charger limit at its maximum (K8, C18).
- [x] Should heat pumps be registered as thermostats, given how slowly they react to a lower target?
  - **Decided (2026-12-14):** they may be registered, and the setup flow warns that a heat pump reacts too slowly to help much within the hour.

## Sources

- [amsleser.no wiki: MQTT payload formats](https://wiki.amsleser.no/en/api/mqtt)
- [easee\_hass: Easee integration for Home Assistant](https://github.com/nordicopen/easee_hass)
- [Easee developer docs: Load balancing and dynamic current](https://developer.easee.com/docs/load-balancing)
- [Easee API reference: Set dynamic charger current](https://developer.easee.com/reference/charger_setdynamicchargercurrent)
- [Home Assistant developer docs: Custom card](https://developers.home-assistant.io/docs/frontend/custom-ui/custom-card)
- [Home Assistant community: Embedded Lovelace card in an integration](https://community.home-assistant.io/t/developer-guide-embedded-lovelace-card-in-a-home-assistant-integration/974909)
- [ad-ElectricalManagement README](https://github.com/Pythm/ad-ElectricalManagement)
