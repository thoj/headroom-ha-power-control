# Headroom

Whole-home power limiter for Home Assistant. Headroom keeps the home's grid import in
every clock hour under a tariff limit. It throttles Easee chargers, switches off chosen
loads and turns down thermostats, while still getting each car charged by its deadline.

> **Not ready for use.** Headroom is tested in simulation and inside a test Home Assistant,
> not yet on a real home. Try it with **Dry run** on. Setup and use are in the
> [user guide](docs/user-guide.md).

> **HACS installs Headroom.** The throwaway probe from step 0 now lives in `probe/`, out of
> HACS's way; install it by hand if you need it (see its
> [README](probe/custom_components/head_probe/README.md)). If HACS installed the probe for you
> before, its next update replaces the probe with Headroom.

## Status

The work follows [the implementation plan](docs/Implementation.md):

| Step | What | State |
| --- | --- | --- |
| −1 | Repository, empty integration, checks | Done |
| 0 | Probes on a real charger and Home Assistant | Home Assistant probe run on the real home; two-car session and charger script still to do |
| 1 | Control core and simulator: one charger under a fixed budget | Done |
| 2 | Full control logic in simulation | Done except replaying a real winter month, which waits for the export: several chargers, shared circuits, cars and deadlines; loads and thermostats in one shed order; dynamic budget; phase switching and the safety net; limits-only mode, overrides and the master switch |
| 3 | Home Assistant layer | Done: setup flow, entities, stored state, dry run, reason log, status card, English and Norwegian |
| 4 | Home Assistant in Docker | Level 4 tests pass on 2026.12.2; in CI on every push, nightly on the beta |
| 5 | Real home and release | Not started |

Specifications: [requirements](docs/requirements.md), [simulation](docs/Simulation.md),
[testing](docs/Testing.md).

## Layout

```
custom_components/headroom/   the integration (installed by HACS)
    core/                     control logic, no Home Assistant imports
    easee.py                  commands to Easee actions, shared with the simulator
    frontend/headroom-card.js the status card
simulator/                    simulated house, meter, Easee charger and car
scenarios/                    one YAML file per scenario
tests/unit/                   level 1
tests/simulation/             level 2
tests/homeassistant/          level 3, inside Home Assistant's test framework
tests/card/                   level 3, the status card in Node
tests/docker/                 level 4: Home Assistant in Docker, stand-in reader and Easee charger
tools/traceability.py         lists must requirements that have no test
tools/dryrun_report.py        compares a week of dry run with what the house did (step 5)
tools/probe/                  real-charger probe script (step 0)
probe/custom_components/head_probe/  throwaway Home Assistant probe (step 0), installed by hand
```

## Development

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements_dev.txt
```

```bash
.venv/bin/ruff check . && .venv/bin/ruff format --check . && .venv/bin/mypy
```

```bash
.venv/bin/pytest --cov
```

```bash
.venv/bin/python -m simulator scenarios/*.yaml
```

```bash
.venv/bin/python -m simulator.random_runs --seeds 1000
```

```bash
.venv/bin/python tools/traceability.py
```

A failing scenario or seed writes its timeline as CSV to `sim-output/`.

The Home Assistant tests need their own environment, on Python 3.14 with Home Assistant 2026.10,
the oldest release Headroom supports. With [uv](https://docs.astral.sh/uv/), which can also
fetch Python 3.14:

```bash
uv venv -p 3.14 .venv-ha && uv pip install -p .venv-ha/bin/python -r requirements_ha_test.txt mypy
```

```bash
.venv-ha/bin/mypy custom_components/headroom/*.py && .venv-ha/bin/pytest -p no:sugar tests/homeassistant
```

The card's tests need Node 22 or later:

```bash
node --test tests/card/*.test.mjs
```

Level 4 starts a throwaway Home Assistant and Mosquitto in Docker, sets everything up through
the API and removes it again. It needs Docker with Compose and takes about two minutes:

```bash
.venv/bin/pip install -r requirements_docker_test.txt && .venv/bin/pytest tests/docker
```

`--ha-version beta` runs it against the Home Assistant beta.

## Licence

MIT
