# Headroom user guide

Headroom keeps the home's grid import in every clock hour under a budget you set. It slows
chargers, switches off chosen loads and turns down thermostats, and still gets each car
charged by its deadline. Everything is set up in the Home Assistant UI; no YAML is needed.

> **Not ready for daily use.** Headroom has been tested in simulation and inside a test
> Home Assistant, not yet on a real home. Turn on **Dry run** first (see below) and watch what
> it would do before you let it send anything.

## What you need

- Home Assistant 2026.10 or later.
- An AMS meter reader (amsleser.no type) with an import power entity in W or kW. An hour
  import entity in kWh helps but is optional; without it Headroom adds up the power itself.
- Chargers of either kind:
  - **Easee**, through the [Easee integration](https://github.com/nordicopen/easee_hass).
    Headroom reads each charger's status, power, current, dynamic charger limit, reason for no
    current and online entities: enable any of them the Easee integration leaves disabled. The
    charger form shows which ones Headroom found.
  - **Any other charger** whose current limit Home Assistant can set through a number entity
    in A, with a power sensor (see [Other chargers](#other-chargers)).
- Turn off Easee smart charging and any other service that sets the charger limits (Tibber
  load balancing, for example), or set the charger to **Limits only** ([below](#letting-tibber-decide-when-to-charge)). Headroom logs
  every limit change it did not make, so you can see when something else changes it.

## Install

1. In HACS, open the **⋮** menu, choose **Custom repositories**, and add
   `https://github.com/thoj/headroom-ha-power-control` as an **Integration**.
2. Find **Headroom** in HACS, download it, and restart Home Assistant.

Without HACS, copy `custom_components/headroom/` into your Home Assistant
`config/custom_components/` and restart.

## Set up

1. **Settings > Devices & services > Add integration > Headroom.**
2. Pick the meter's **import power** entity, and the hour import, month threshold and month
   peak entities if your reader has them.
3. Enter the **hour budget** in kWh: the most the home may import in one clock hour. There is
   no default. The form lists typical tariff steps (2, 5, 10, 15, 20, 25 kWh); the budget is
   usually the top of the step you want to stay in.
4. To try Headroom without it sending anything, turn on **Dry run** under **Configure** now,
   before adding a charger: Headroom writes a charger's phase mode as soon as it controls it.
5. On the Headroom integration page, use the **+** menu to add, in this order:
   - **Cars:** battery capacity, and the car's state of charge entity if it has one.
   - **Chargers:** choose **Easee charger** or **Another charger**. For an Easee charger, pick
     the device: Headroom finds its status and power entities and shows them for you to check.
     For another charger, see [Other chargers](#other-chargers). Then set the phase mode,
     maximum current, priority and linked car. An Easee charger's **phase mode is written to
     the charger** once, when Headroom starts: 1 phase, 3 phase, or for **Switchable** Easee's
     automatic mode, which lets Headroom move the charger between 1 and 3 phases through the
     circuit limit.
   - **Loads:** a switch and its rated power. Loads and thermostats share one shed order.
   - **Thermostats:** a climate entity, its rated power, and how far to turn it down.

Change any item later with its **⋮ > Reconfigure**, and the global settings with
**Configure > Settings**. Headroom reloads with the new settings at once. Until there are two
loads, thermostats or chargers to put in order, **Configure** opens the settings directly.

### Shed order and charger priority

**Configure** shows both orders in one place, so you do not need to open each item:

- **Shed order** lists every load and thermostat in one list. Drag them into order: the top
  one is shed first and turned back on last. A table above the list shows each item's name,
  entity and rated power. Every item stays in the list; to remove one, delete it on the
  integration page. Saving numbers them 1, 2, 3 in that order.
- **Charger priority** has one number per charger, with a table of their current and linked
  car. 1 is the highest priority, and chargers with the same number share the power evenly.
  The form shows the priority in use, including one set from a dashboard, and saving replaces
  it.

Each item's own **Reconfigure** form still has its shed order or priority, and a new item goes
last.

### Other chargers

A charger that is not an Easee works with Headroom when Home Assistant has a **number**
entity for its current limit, in A, such as the limit setting many charger integrations offer,
or an `input_number` that your own automation passes on to the charger. Its form asks for:

| Field | What to pick |
| --- | --- |
| Current limit | The `number` or `input_number` that sets the charger's current, in A. Headroom writes it with **set value**. The minimum and maximum current must lie within its range. |
| Power sensor | The charger's power, in W or kW. |
| Status entity (optional) | A sensor with the charger's state, such as *Charging*, *Disconnected* or *Completed* (OCPP's states work too), or a binary sensor that is on while a car is plugged in. |
| Charging switch (optional) | A switch or `input_boolean` that allows charging while it is on. With one, Headroom pauses the charger by turning it off. |

How Headroom stops it when not even the minimum current fits: with a charging switch it turns
the switch off; without one it sets 0 A if the number goes down to 0; otherwise it holds the
minimum current. Without a switch there is no **not before** time for the car.

Compared with an Easee charger, Headroom cannot do three things for another charger:

- **No safety limit.** An Easee circuit falls back to its offline limit by itself if Headroom
  stops. Another charger keeps the last limit Headroom wrote.
- **No phase switching.** Its phase mode is 1 phase or 3 phase, and Headroom never writes it.
- **No unplug without a status entity.** Headroom then knows only whether the charger draws
  power, so it cannot tell a waiting car from an unplugged one, and the linked car's session
  does not end when the cable is pulled out.

### Letting Tibber decide when to charge

Tibber's smart charging picks the cheapest hours for the car, and its grid rewards depend on
letting it decide. It stops a charger by setting its limit to 4 A and starts it with a higher
limit. To keep that and still stay under the budget, set the charger's **Control mode** to
**Limits only** (under **Reconfigure** on the charger) and leave smart charging on:


- Tibber decides when the car charges. Headroom never pauses or resumes the charger, and leaves
  a 4 A limit alone.
- While Tibber has it charging, Headroom lowers the limit to what fits the budget, and lowers it
  again each time Tibber raises it.
- When even the minimum current does not fit, Headroom sets 0 A, which stops charging, for at
  least 5 minutes. Then it allows the minimum again, and more as room comes back. If Tibber
  sets its own limit meanwhile, Tibber has taken over again.
- Headroom does not warn that another service changes the limit, but every change it did not
  make is still in the diagnostics.
- Not-before times and **Charge now** do not apply to the charger: Tibber's plan does.

Headroom cannot see Tibber's plan. If Tibber's hours end while Headroom has the charger at
0 A, and Tibber does not set its 4 A again, Headroom lets the car charge again when there is
room.

### Dry run

**Configure > Settings > Dry run** makes Headroom calculate and log every action without sending
anything to chargers, loads or thermostats. Notifications are still sent. The status shows
**Dry run** while it is on. Leave it on for a day or two and read the log (below).

In dry run Headroom acts as if each charger had taken its limit, so the log shows each action
once and what Headroom would do next. The house does not respond as it would in real control,
so a reduction can be followed by more, smaller ones.

### Advanced: budget window

At the bottom of **Configure > Settings**, the folded **Advanced** section holds the budget window
length. Leave it at 60 minutes; shorter windows are for tests only.

## Entities

Headroom adds one device for the home and one for each charger, car, load and thermostat.

| Device | Entities |
| --- | --- |
| Headroom | Status, energy this hour, projected hour use, effective hour budget, headroom power, tariff step, month average and the three month peaks, last action; **hour budget**, **budget mode**, **Headroom control** (the master switch) |
| Charger | State, allocated current, phases in use; **priority**, **charge now**, **excluded** |
| Car | State of charge and where it came from, energy needed (with the expected finish), deadline; **target charge**, **ready by**, **assumed state of charge** |
| Load | Shed |
| Thermostat | Turned down, target to restore |

The entities in **bold** are settings: dashboards and automations can change them, and a
change applies at once and survives a restart. A value the settings form would refuse is
refused here too, with the reason. If you later change the same value under **Configure** or
**Reconfigure**, that newer value is used.

- **Status** is one of: normal, limiting, shedding, over budget (nothing more can be reduced),
  safe mode (the meter is lost; chargers drop to their minimum), dry run, or off.
- **Headroom control** off lets go of everything: shed loads come back on, thermostats are
  restored, paused chargers resume and get their maximum current.
- **Charge now** ignores the car's plan and goes first, but still keeps to the hour budget.
  It turns off when the cable is unplugged. **Excluded** leaves the charger alone.
- **Assumed state of charge**: set it when the car reports nothing, for example from an
  automation when you plug in.

## The status card

Headroom adds its card to your dashboards' resources by itself. Edit a dashboard, choose
**Add card** and search for **Headroom**. Its editor has three settings: title, whether to
show shed loads and thermostats, and whether to show the last action. The card follows the
dashboard theme, light or dark, and your language (English or Norwegian). When another
service changed a charger's limit in the last 24 hours, the charger's row says so.

In YAML:

```yaml
type: custom:headroom-card
title: Headroom
show_shed: true
show_last_action: true
```

### Dashboards kept in YAML

If your dashboard resources are kept in YAML, Headroom cannot add the card itself and says so
in the log. Add this line under `lovelace:` in `configuration.yaml` and restart:

```yaml
lovelace:
  resources:
    - url: /headroom/headroom-card.js
      type: module
```

### Without the card

Everything the card shows is in Headroom's entities, so built-in cards work too. An example,
for a charger named Garage with the car Tesla and a load named Water heater (entity ids follow
the names you gave, and the language Home Assistant had when the entities were made; check
yours under **Settings > Entities**):

```yaml
type: vertical-stack
cards:
  - type: entities
    title: Headroom
    entities:
      - sensor.headroom_status
      - switch.headroom_headroom_control
      - sensor.headroom_last_action
  - type: gauge
    entity: sensor.headroom_projected_hour_use
    name: Projected this hour
    min: 0
    max: 10
    needle: true
    severity:
      green: 0
      yellow: 4
      red: 5
  - type: glance
    entities:
      - sensor.headroom_energy_this_hour
      - sensor.headroom_effective_hour_budget
  - type: entities
    title: Garage
    entities:
      - sensor.garage_state
      - sensor.garage_allocated_current
      - sensor.garage_phases_in_use
      - switch.garage_charge_now
  - type: entities
    title: Tesla
    entities:
      - sensor.tesla_state_of_charge
      - sensor.tesla_deadline
      - number.tesla_target_charge
      - time.tesla_ready_by
  - type: conditional
    conditions:
      - condition: state
        entity: binary_sensor.water_heater_shed
        state: "on"
    card:
      type: entities
      entities:
        - binary_sensor.water_heater_shed
```

## The log and diagnostics

Every action is logged with its reason, for example "Garage reduced from 16 A to 10 A:
projected 5.3 kWh against a budget of 5.0". The **last action** entity shows the latest, with
the last ten in its attributes. The circuit limit renewed every 10 minutes, which changes
nothing, is left out of the log; the diagnostics show when it was last renewed, and a renewal
that fails is logged.

When something looks wrong, open the Headroom integration, **⋮ > Download diagnostics**, and
send the file. It holds the settings, the entities Headroom found for each charger, the last
status, the reason log (the last 100 actions), the last circuit limit renewal, and per charger
every limit change Headroom did not make, with the time and what Headroom had sent.
That last list shows another service changing the limits.

## When something goes wrong

| What you see | What it means | What to do |
| --- | --- | --- |
| Status **Safe mode** | Headroom lost the meter: the import power entity has had no usable value for 2 minutes. A shorter dropout is bridged with the last value, and after a restart Headroom waits up to 2 minutes for the meter's first value before it decides anything. Chargers drop to their minimum current; loads and thermostats stay as they are. | Check the meter reader and its MQTT connection. Headroom goes back to normal by itself when values come again. |
| Status **Over budget** | Everything Headroom may reduce is already down, and the hour still looks set to go over. | Nothing to fix in Headroom: the rest of the house is drawing more than the budget. Raise the budget, or add loads or thermostats it may shed. |
| A charger's row says its limit was set by another service, or the diagnostics list limit changes by others | Something else, usually Easee smart charging or Tibber, changes the charger's dynamic limit. The two fight over it. | Turn off Easee smart charging and Tibber's load balancing for that charger, or set the charger to **Limits only** (see [Letting Tibber decide when to charge](#letting-tibber-decide-when-to-charge)). In limits only, Tibber's changes are expected and do no harm. |
| A notification says a charger **is not charging** a car although Headroom allows it | The car is connected and needs energy, Headroom has not paused it, but nothing has flowed for 15 minutes. The charger's own reason is in the message. On Easee, "limited by charger max limit" usually means smart charging, a schedule or the charger's maximum current holds it back. | Check the charger's smart charging, schedule and maximum current in the Easee or Tibber app, and the car's own charging schedule. |
| A notification says **smart charging is on** for a charger | The charger is in **Full control**, but Easee's smart charging (Tibber, for example) also starts, stops and limits it. | Turn smart charging off in the Easee or Tibber app, or set the charger to **Limits only** to let that service decide when to charge. |
| The log shows an action that **failed** | The Easee action was refused or did not reach the charger, for example while the Easee cloud is down. | When the charger does not show the new limit, Headroom sends it again. If it keeps failing, check the Easee integration. |
| The log shows **offline limit set to …** failed, with `check_charger_current() missing 1 required positional argument: 'time_to_live'` | A bug in the Easee integration (easee_hass 2026.11.0): its `set_circuit_offline_limit` action fails whatever Headroom sends. | Nothing to fix in Headroom. Set the circuit's offline limit in the Easee app until the Easee integration is fixed; it is the current the chargers fall back to if Headroom stops. |
| Headroom's **energy this hour** is far from the meter's own hour figure | Headroom reads the wrong entity, or the power unit is wrong. | Check the import power and hour import entities under **Configure**. |
| "This device is not an Easee charger" when adding a charger | The device picked is not from the Easee integration. | Pick the charger device itself, not the Easee site or circuit. |
| A charger is added but never slowed down | Headroom cannot read its status or power, or it is **Excluded**. | Check the charger's entities with **Reconfigure**, and that **Excluded** is off. Enable the Easee entities it needs. |
| A setting entity refuses a value | The value does not fit the other settings; the message says why. | Change it under **Configure** or **Reconfigure** instead, where the form shows the reason next to the field. |
| The card is not in the card picker | The dashboard resource is missing, or the browser has the old page. | Reload the browser. With YAML dashboards, add the resource line (above). |

To hand everything back at once, turn off **Headroom control**: loads come back on, thermostats
are restored and chargers get their maximum current.

To ask for help, download the diagnostics (**⋮ > Download diagnostics** on the integration) and
send the file with the time it went wrong. It holds no passwords or tokens.
