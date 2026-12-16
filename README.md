# Headroom

**Keep your home under its hourly power limit, and still have the car charged by morning.**

Norwegian grid companies set the capacity charge from the three highest hours of the month, so
one hour with the car, the water heater and the oven on together can cost you a month at a
higher step. Headroom is a Home Assistant integration that watches the hour as it goes and
steps in only when it has to. It slows chargers, switches off loads you choose and turns
down thermostats. When the pressure is gone, it puts everything back.

> **Status: being tried on a real home.** Headroom passes its tests in simulation, inside Home
> Assistant's test framework, and on a real Home Assistant in Docker. It is now running in
> **dry run** on one home, where it works everything out and logs it but sends nothing. Use it
> the same way: turn on dry run first and read what it would have done.

## What it does

- **Watches the hour.** Every 10 seconds it projects the hour's import from the energy so far
  and the power now, and compares that with your hour budget.
- **Takes the smallest step that fits.** It lowers charger current first, then sheds loads and
  turns down thermostats, then slows cars that are short on time, and pauses a charger only
  as a last resort. Each step is undone once there has been room for a minute.
- **Gets the car charged.** Give each car a target and a ready-by time. A car at risk of
  missing it gets current ahead of the others, and you get a notice if it cannot make it.
- **Shares out the current.** Several chargers share the headroom by priority. Chargers on one
  Easee circuit share its rating, and switchable chargers move between 1 and 3 phases.
- **Follows your tariff step.** In dynamic mode the budget rises to the top of the step the
  month has already reached, without pushing the month into the next one.
- **Fails safe.** If Home Assistant or Headroom stops, the Easee circuit falls back to a low
  offline limit by itself. If the meter goes quiet, chargers drop to their minimum.
- **Explains itself.** Every action is logged with its reason, such as *"Garage reduced from
  16 A to 10 A: projected 5.3 kWh against a budget of 5.0"*.
- **Leaves you in charge.** A master switch, **charge now** and **excluded** per charger, and
  a **limits only** mode for chargers that Tibber or another service starts and stops.

Everything is set up in the Home Assistant UI; no YAML is needed. It speaks English and
Norwegian, and comes with its own dashboard card.

## What you need

- **Home Assistant 2026.10** or later.
- **An AMS meter reader** of the amsleser.no type, with an import power sensor. Its hour,
  threshold and month peak sensors help but are optional.
- **One or more chargers:** Easee chargers through the
  [Easee integration](https://github.com/nordicopen/easee_hass), with Easee smart charging
  off or the charger set to **limits only**, or any other charger whose current limit is a
  number entity in Home Assistant. Only Easee chargers get the safety limit and phase
  switching ([other chargers](docs/user-guide.md#other-chargers)).
- Optional: switches for loads Headroom may turn off, such as a water heater, and climate
  entities for thermostats it may turn down.

## Install

1. In HACS, open the **⋮** menu, choose **Custom repositories**, and add
   `https://github.com/thoj/headroom-ha-power-control` as an **Integration**.
2. Find **Headroom** in HACS, download it, and restart Home Assistant.
3. Go to **Settings > Devices & services > Add integration > Headroom**.

Pick the meter's sensors and enter your hour budget, then turn on **Dry run** under
**Configure** before you add a charger. After that, add your cars, chargers, loads and
thermostats from the integration page. The [user guide](docs/user-guide.md) takes you through
every step, the entities, the card, and what to do when something goes wrong.

## Safety

- Headroom sets only the Easee **dynamic** limits. It never changes a charger's or a circuit's
  maximum limit.
- The circuit limit is renewed every 10 minutes with a 15-minute time to live. If Headroom
  stops sending, the circuit drops to its offline limit by itself. A charger of another make
  has no such limit: it keeps the last current Headroom set.
- In dry run, nothing is sent to chargers, loads or thermostats. Notifications are still sent,
  so you see what you would have been told.

## Documentation

| Document | For |
| --- | --- |
| [User guide](docs/user-guide.md) | Installing, setting up and using Headroom |
| [Requirements](docs/requirements.md) | What Headroom must do, rule by rule |
| [Implementation plan](docs/Implementation.md) | The steps, and the decisions taken on the way |
| [Simulation](docs/Simulation.md) and [testing](docs/Testing.md) | How it is tested, from unit tests to a real home |
| [Real-home checklist](docs/real-home.md) | The dry-run week and first real control |

## Development

Headroom's control logic is a pure function in `custom_components/headroom/core/`, with no
Home Assistant imports. It is tested at five levels:

1. **Unit tests** of the core.
2. **A simulator** with a house, meter, chargers and cars: written scenarios, plus random
   days (100 on every push, 1,000 every night).
3. **Home Assistant's test framework**, plus the card in Node.
4. **A real Home Assistant in Docker**, with MQTT, a stand-in meter reader, a stand-in Easee
   charger and a generic charger made of helpers.
5. **The real home.**

```
custom_components/headroom/   the integration HACS installs
    core/                     control logic, no Home Assistant imports
    chargers/                 one module pair per charger type: Easee and generic
    frontend/headroom-card.js the status card
    brand/                    the icon, drawn by tools/make_icon.py
simulator/, scenarios/        the simulated home and its scenarios
tests/unit/                   level 1
tests/simulation/             level 2
tests/homeassistant/          level 3, in Home Assistant's test framework
tests/card/                   level 3, the card in Node
tests/docker/                 level 4, Home Assistant in Docker
tools/traceability.py         lists must-requirements that have no test
tools/dryrun_report.py        compares a dry-run week with what the house did
tools/probe/, probe/          the early probes of a real charger and Home Assistant
```

The core and the simulator (Python 3.13 or later):

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements_dev.txt
```

```bash
.venv/bin/ruff check . && .venv/bin/ruff format --check . && .venv/bin/mypy && .venv/bin/pytest --cov
```

```bash
.venv/bin/python -m simulator.random_runs --seeds 1000
```

A failing scenario or seed writes its timeline as CSV to `sim-output/`.

The Home Assistant tests run on Python 3.14 with Home Assistant 2026.10, the oldest release
Headroom supports. That release turns calls Home Assistant has deprecated into errors.
[uv](https://docs.astral.sh/uv/) can fetch Python 3.14:

```bash
uv venv -p 3.14 .venv-ha && uv pip install -p .venv-ha/bin/python -r requirements_ha_test.txt mypy
```

```bash
.venv-ha/bin/mypy custom_components/headroom/*.py && .venv-ha/bin/pytest -p no:sugar tests/homeassistant
```

The card needs Node 22 or later:

```bash
node --test tests/card/*.test.mjs
```

Level 4 needs Docker with Compose. It starts a throwaway Home Assistant and Mosquitto, sets
everything up through the API, and removes them again in about two minutes.
`--ha-version beta` runs it against the beta:

```bash
.venv/bin/pip install -r requirements_docker_test.txt && .venv/bin/pytest tests/docker
```

CI runs all of this on every push, and level 4 against the beta every night.

### Releases

HACS shows a GitHub release's version and offers each new release as an update; without
releases it shows commit hashes. To publish one:

1. Raise `version` in `custom_components/headroom/manifest.json` and commit it.
2. Check that CI passed on that commit.
3. Push an annotated tag with the release notes as its message:
   `git tag -a v0.2.0 -F notes.md && git push origin v0.2.0`.

The release workflow checks that the tag matches the manifest and publishes the release with
the tag's message as its notes.

## Licence

[MIT](LICENSE)
