# Simulation plan

The control logic runs against a simulated house on a simulated clock. A full month can be replayed in seconds, with no Home Assistant and no hardware.

## How the simulator fits together

&#91;embedded content: simulator parts · scenario, clock, simulated house, control logic, checks\]

A scenario and a simulated clock drive a simulated house. The control logic reads the house and sends commands back, exactly as it does in Home Assistant, and a recorder checks every tick.

## Code rules that make simulation possible

The control logic must be plain Python that knows nothing about Home Assistant. Without that, it cannot be simulated. These rules put requirement N5 into practice.

- **R1** The control logic lives in its own package and imports nothing from Home Assistant.
- **R2** It reaches the outside world only through readings in and commands out: the meter, charger, load and thermostat readings, and the commands for each. Home Assistant turns entities into readings and commands into actions, and the simulator does the same with its devices. Each charger type supplies the actions for its chargers and the traits the core plans with (G1).
- **R3** It never reads the system clock. The current time is passed in with every call.
- **R4** One control step is one function call. Readings and the time go in, and a list of commands comes out.
- **R5** Everything it remembers between steps sits in one state object that can be saved and loaded.
- **R6** It uses no randomness, so the same inputs always give the same commands.
- **R7** Every command carries its reason, in the same words that go to the log.

## Simulated devices

Each simulated device behaves like the real one, including the ways the real one fails.

| Device | What it models | Faults it can inject |
| --- | --- | --- |
| Clock | Fixed ticks, default 10 seconds, across hour and month boundaries | A jump forward, as after a restart |
| House load | Power the addon does not control, from a recorded or generated profile | A sudden peak, such as oven and hob together |
| Meter | Import power at a set interval, hour import that resets on the hour, month threshold | Stops reporting, late values, no hour import entity, clock a few seconds off |
| Easee charger | Charger limit, circuit limit with time to live, offline limit, phase mode, pause (the limit goes to 0 A) and resume (the limit goes to 32 A), rounding down to whole amperes, a few seconds of delay before a command takes effect | Unavailable, reboot that clears the limits, cable unplugged, command lost, started or stopped by another service |
| Car | Battery size, charge level, highest current it accepts, 1 or 3 phase, stops at its own target | Draws less than offered, charge level stale or missing, does not resume after a pause |
| Switch load | Rated power and an on and off cycle of its own, such as a water heater | Unavailable, switched by hand |
| Thermostat | A room that cools toward the outdoor temperature and heats when below target | Unavailable, target changed by hand, mode changed |

The simulated Easee charger follows Easee's documentation. The hardware tests confirm each documented behaviour on a real charger, and the simulator is corrected where they differ.

## Scenarios

A scenario is one small file that sets up a house, lists timed events and states what must be true at the end. Anyone can add one without writing Python.

```yaml
name: cooking peak while charging
hour_budget_kwh: 5
chargers:
  - name: garage
    phase_mode: 3 phase
    car: {capacity_kwh: 60, charge: 40, target: 80, ready_by: "07:00"}
events:
  - at: "17:30"
    house_load_w: 6000
    for_minutes: 40
expect:
  highest_hour_kwh: 5.0
  car_ready: true
```

Version 1 starts with these scenarios. The last column names the requirements each one proves.

| Scenario | Must hold | Covers |
| --- | --- | --- |
| Quiet night, one car | Car reaches its target by 07:00 and no hour passes the budget | C3, S9 |
| Cooking peak while charging | Charger current drops within 15 seconds and returns after the peak | K1, K3, N2 |
| Two chargers, one budget | Higher priority gets headroom first, lower priority is reduced first | C13, C14 |
| Car at risk of its deadline | The at-risk car moves ahead of the car that is on track | S9, S10 |
| House load alone over budget | Everything is reduced and one notification is sent per hour | Control order |
| Loads shed and restored | Shed order, reverse restore and maximum off time are all kept | L3, L4, L5 |
| Thermostat turned down | Target drops by the set degrees, returns exactly, and the room floor is kept | T2, T3, T7 |
| Switchable charger | Drops to 1 phase before it is paused, returns after 5 minutes of room, changes at most once per 10 minutes | C8, C9, C10 |
| Month climbs a tariff step | Budget rises only after the step is reached and resets at month start | B5, B8, B10 |
| Spike early in the month | One uncontrolled peak with fewer than three days of data leaves the budget static | B7, B8 |
| Reader gives the month values | Installed partway through the month, the budget comes from the reader's threshold and peaks, capped to keep the step | B6 |
| Meter goes silent | Safe mode starts within 60 seconds | M5, K6 |
| Addon stops | Circuit falls to the offline limit when the time to live runs out | U6, U7 |
| Charger reboots, cable plugged in | Limits are sent again | U9 |
| Car on one phase | A 1 phase car at a 3 phase charger counts 230 W per ampere, from power against current | C6, C11 |
| Safety net off | No circuit limit is sent to a charger that does not switch phases | U10 |
| Car is offline | Plan uses the assumed charge and the assumption never ends the session | S3, S5, S7 |
| Restart in the middle of an hour | Hour total, shed loads and stored targets come back, and nothing is left off | N3, L8, T10 |
| Last minutes of the hour | No increase in the last 5 minutes and no spike into the next hour | K5 |
| Nothing changes for an hour | No charger updates except time to live renewals | U1, U8 |
| A person interferes | Switches and targets changed by hand are left alone | L6, L7, T9 |
| Loads shed after chargers pause | With the setting on, the charger is paused before a load is turned off | K9 |
| Limits-only charger | Another service starts charging with a 20 A limit and stops it with 4 A, as on the real home; the addon sends limits only, leaves the 4 A alone, lowers the 20 A to what fits, uses 0 A as the last resort and never pauses or resumes | O2, O4, O6, O7 |
| Charge now | The car skips its not-before time and goes ahead of a higher priority charger, within the budget | C18 |
| Excluded charger | Set to its maximum once, then left alone, and its draw counts as house load | C18 |
| Master switch | Off: loads back on, charger at its maximum, circuit limit released; on: control comes back | K8 |
| Another service changes the limit | The addon sets its limit again, tells the user once, and logs each change it did not make | O10, O11, O12 |
| Replay of recorded history | A history CSV drives the house load, less the charger the simulation stands in for | Replay |

## Rules checked on every tick

These rules are checked at every tick of every run, whatever the scenario. A run fails at the first broken rule and reports the time and the full state.

- No hour ends over budget while a charger was still above its minimum or a sheddable load was still on. In dynamic mode the budget is worked out apart from the control logic, from what the house really imported, so the month never climbs a step the addon could have avoided.
- No charger limit is below the charger's minimum or above its maximum.
- No charger is updated sooner than the minimum interval, except for a budget reduction.
- No update repeats the value the charger already reports, except a time to live renewal.
- No phase change comes within 10 minutes of the one before.
- No circuit limit runs out while the addon runs, and every safety net carries a time to live.
- No load is off longer than its maximum off time, and no thermostat is down longer than its maximum.
- No thermostat stays turned down once its room is below the lowest room temperature.
- No load is turned on that the addon did not turn off.
- No pause, resume, start or stop is sent to a charger in limits-only mode. Its limit may be 0 A, the last resort (O6).
- An hour in which the master switch was off is not judged against the budget, and an excluded charger is never counted as one the addon could have reduced.
- The two maximum limit actions are never called.
- Every command has a reason.

Each step reacts to the meter value it sees, so the rules allow 30 seconds to react: after each jump in house load, and after a load or thermostat or Home Assistant itself comes back from being unavailable. Short stretches over budget may add up to 2 minutes in an hour; one stretch longer than 30 seconds fails the run.

## Results, random runs and replay

Every run ends in pass or fail plus a short set of figures, so two versions of the logic can be compared.

- **Figures per run:** highest hour in kWh, hours over budget, energy delivered to each car, deadlines met, updates sent to each charger, phase changes, and minutes each load was off.
- **Timeline:** a failed run writes a CSV file and a chart of power, budget and commands over time.
- **Random runs:** the simulator generates days with random house load, plug-in times and charge levels from a seed. 1,000 seeds run every night, and a seed that fails becomes a named scenario.
- **Replay:** recorded history of the import power sensor, exported from the real home as CSV, drives the house load. Replaying the worst winter month shows which tariff step the addon would have held.
  - Export from Home Assistant's history page: pick the import power entity and the chargers' power entities, choose the month, and download the data as CSV. The file has the columns entity_id, state and last_changed.
  - In the scenario, `replay` names the file, the import entity and the entities to subtract (the chargers, which the simulated chargers stand in for), and `unit` W or kW. `scenarios/replay_sample.yaml` shows the format with two made-up days.
- **Speed:** a simulated day runs in under 1.5 seconds, so the whole scenario set finishes in under a minute. (Raised from 1 second in step 2 part 4, when phase tracking and the safety net took a day to about 1.03 s; the 27 scenarios then ran in 9 s.)
