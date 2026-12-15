# Implementation plan

The addon is built from the inside out in seven steps. The repository is set up first, the real charger and Home Assistant are probed next, the control logic is then proven in simulation, and Home Assistant and the real home come last. Each step ends at a gate that must pass before the next one starts.

## Roadmap

&#91;embedded content: roadmap · 7 steps, 6 gates\]

Steps 1 and 2 need no Home Assistant and no hardware, so most of the logic is finished and tested before the first line of integration code.

## Step −1: repository setup

One repository holds both Headroom and the probes, and it is set up before anything else so that even the throwaway code is versioned and checked.

- [ ] Create the Headroom repository as a public repository under the MIT licence, with the folder layout shown at the end of this tab.
- [ ] Add an empty Headroom integration: the manifest with the domain headroom, a setup that does nothing, and an empty `core` package.
- [ ] Add the probe area. The charger script goes in `tools/probe/`, and the throwaway Home Assistant integration goes in `probe/` under its own domain, headroom\_probe, so it never collides with Headroom.
- [ ] Add code style and type checks, and the test runner with one passing test.
- [ ] Add the pipeline that runs those checks, hassfest and the HACS validation on every change.
- [ ] Write a short README that says what Headroom is and that it is not ready for use.

**Gate:** the empty Headroom installs through HACS as a custom repository on a test Home Assistant, loads without errors, and the pipeline is green.

## Step 0: probes

The real charger and Home Assistant are both probed before the addon is designed in detail, because several design choices rest on how they actually behave.

- [ ] Write the probe script. It calls the Easee actions through the Home Assistant API and logs what the charger reports.
- [ ] Run the charger probes listed in the Testing tab: time to live unit, fallback to the offline limit, charger limit expiry, reboot and unplug, 6 A on 3 phases, phase switching with phase 3 at 0 A, read-back delay and update rate.
- [x] Note which amsleser.no values exist as entities on the installed reader. Recorded under open questions in the requirements.
- [ ] Note the grid company's tariff steps and peak rule.
- [ ] Export one winter month of import power history for replay.

**Home Assistant probe.** A throwaway integration is installed by hand on the real home. It reads the meter entities, shows projected hour use, and sets one charger's limit from a number entity through the Easee action. None of its code is kept, only the answers to these questions:

- [ ] Can the integration call the Easee actions for a charger picked in setup, and how is that charger named in the call?
- [ ] Which Easee entities give status, power and the reported limit, and how fast do they update?
- [ ] How often do the meter entities update, and is the hour import entity usable as it is?
- [ ] Does a setup flow with entity pickers filtered by unit work as planned?
- [ ] Which Home Assistant mechanism lets chargers, cars and loads be added and removed without a restart?
- [ ] How is state stored so that it survives a restart?
- [ ] Can the control step run every 10 seconds, and on every meter update, without slowing Home Assistant?
- [ ] Can the integration serve a one-line test card and register it by itself, so it shows up in the card picker?

**Gate:** the probe results are written into the Requirements tab, the charger questions there are closed, and the Home Assistant probe has answered its questions.

## Step 1: control core and simulator

This step delivers the smallest thing that works end to end in simulation: one charger held under a fixed hour budget.

- [ ] Define the four interfaces for meter, charger, load and thermostat from what the Home Assistant probe showed, and the one state object (R1 to R5).
- [ ] Build the hour budget, safety margin, projected hour use and headroom (B1 to B3, K1, K2).
- [ ] Build one charger in full control: set limit, pause, resume, minimum and maximum current, power per ampere (C3, C5, C11, C12).
- [ ] Build the update limiter: send only on change, minimum time between updates, reductions at once (U1 to U3, K3, K4).
- [ ] Build the simulator: clock, house load, meter, Easee charger and car, the scenario file reader, the recorder and the always-checked rules.
- [ ] Write the first scenarios: quiet night, cooking peak, nothing changes for an hour, last minutes of the hour.
- [ ] Write the unit tests for each calculation, and the script that lists must requirements with no test.

**Gate:** the first four scenarios pass, and the always-checked rules hold over 1,000 random runs.

## Step 2: full control logic

This step adds every remaining device, mode and safeguard to the control logic, still in simulation only.

- [x] Several chargers with priority and equal split (C13 to C16), and chargers sharing a circuit.
- [x] Cars: real and assumed charge level, energy needed, deadline status and the at-risk rule (S1 to S12).
- [x] Sheddable loads and thermostats in one shed order, with the full reduce and restore order (L1 to L9, T1 to T11).
- [x] Dynamic budget: tariff steps, three highest hours on different days, month rollover (B4 to B10).
- [x] Phase modes, and phase switching through the circuit limit (C6 to C10).
- [x] Safety net: circuit limit with time to live and renewal, read-back and re-send (U4 to U10).
- [x] Limits-only mode with 0 A as the last resort (O1 to O11).
- [x] Safe mode, lost charger, overrides and the master switch (K6 to K8, C18).
- [x] Saving and loading the state object (N3).
- [ ] Write the remaining scenarios, and replay the recorded winter month. The scenarios and the replay are done; the winter month waits for the export from the real home (step 0).

**Gate:** every scenario passes, every must requirement has a test, and the replayed month stays in the chosen tariff step.

## Step 3: Home Assistant layer

This step wraps the finished control logic in a Home Assistant integration without changing the logic itself.

- [x] Setup flow and options: global settings, chargers, cars, loads and thermostats, with entity pickers that filter by unit (E1 to E3).
- [x] The four Home Assistant implementations of the interfaces: meter entities, Easee actions, switches and climate entities.
- [x] The entities the addon creates, and the setting entities that dashboards and automations can change (E4).
- [x] Stored state across a restart (N3).
- [x] Dry-run mode and the advanced setting for window length (N8, N9).
- [x] The reason log and the notifications (N4).
- [x] The status card, served and registered by the integration, with its visual editor (D1 to D11).
- [x] English and Norwegian texts (N7).
- [x] Tests inside the Home Assistant test framework, level 3 in the Testing tab.

**Gate:** the level 3 tests pass, and the hassfest and HACS checks pass.

Done in December 2026: 51 tests inside Home Assistant (tests/homeassistant) and 12 for the card in Node (tests/card), all in CI with hassfest and HACS. The HACS check skips repository topics, which are set at release (step 5). The card has not yet been seen in a real browser; step 4 does that. How to set up and use the integration is in the [user guide](user-guide.md).

## Step 4: Home Assistant in Docker

This step proves the addon on a real, untouched Home Assistant, with a stand-in charger and no real home involved.

- [x] Build the stand-in Easee integration, using what the probes in step 0 showed. It wraps the simulator's charger, circuit and car, so levels 2 and 4 share one model of the charger.
- [x] Build the publisher that sends meter values over MQTT the way the amsleser.no reader does, with the discovery messages from its open firmware.
- [x] Build the Docker setup with a prepared config folder, a test user and an access token. The user and token come from the onboarding API.
- [x] Write the level 4 tests: setup through the API, a reduction within 15 seconds, a real restart, and the fallback when the addon stops.
- [x] Add level 4 to the pipeline: every pull request on the stable version, every night on the beta. It also runs on every push to main, since changes land there directly.

**Gate:** the level 4 tests pass on the stable version and on the beta.

Level 4 found four things the lower levels could not: Home Assistant 2026.12 deprecates two calls Headroom made (`via_device` in device info, now linked through the device registry; `show_advanced_options`, replaced by a collapsed section for the window setting), a circuit was named by its Easee id in the log, and the stand-in had to keep its limits through a restart as a real charger does. The real home then showed a third deprecated call, the device lookup behind the card's car link, which level 4 missed because its charger had no car. **Decided 2026-12-15:** Headroom supports Home Assistant 2026.10 and later, and level 3 runs on 2026.10, which turns deprecated calls into errors.

## Step 5: real home and release

The addon goes onto the real home in small steps, and control is switched on only after a week of watching.

- [ ] Install the addon on the real home through HACS as a custom repository.
- [ ] Run in dry-run mode for a week, and compare the logged actions with what the house did.
- [ ] Switch control on for one charger with a generous budget.
- [ ] Lower the budget to the wanted tariff step, and add loads and thermostats.
- [ ] Run a charger in limits-only mode with Tibber for a few days.
- [ ] Run the charger probes again on the release version, and correct the simulated charger where they differ.
- [x] Write the user guide: setup, settings and what to do when something goes wrong ([user guide](user-guide.md); the real-home checklist is [real-home.md](real-home.md), with `tools/dryrun_report.py` for the dry-run week).
- [x] Publish releases through HACS: pushing a version tag publishes a GitHub release (`.github/workflows/release.yml`, README "Releases"). 0.2.0 was the first, 2026-12-15.
- [ ] Publish version 1.

**Added 2026-12-15:** charger types (G1 to G5). The core plans with what a charger can do (`ChargerTraits`: how it stops, what a resume leaves, whether it has circuit limits and a phase mode setting), and each type in `chargers/` reads and controls its chargers. A new type is a module pair there and a line in each registry; the control logic does not change. The simulator has a generic charger (`simulator/generic.py`) and three scenarios for it, and level 4 sets one up from helpers.

**Done:** version 1 is published when every gate has passed and the real home has run one week on the real budget with no avoidable hour over budget.

## Decisions each step needs

Every open question in the Requirements tab blocks one step. This table shows which step, and where the answer comes from.

| Decision | Needed before | Answer comes from |
| --- | --- | --- |
| Whether 6 A holds on 3 phases | Step 1 | Charger probe |
| Which amsleser.no values exist as entities | Step 1 | A look at the installed reader |
| How the interfaces map onto Home Assistant: setup, stored state, adding devices, Easee calls | Step 1 | Home Assistant probe |
| Time to live unit, and fallback when the addon stops | Step 2 | Charger probes |
| Phase mode a switchable charger needs, and whether the car keeps charging through a switch | Step 2 | Charger probe |
| How two chargers on one circuit behave | Step 2 | Charger probe |
| Tariff steps and peak rule | Step 2 | The grid company |
| Default reduction order | Step 2 | Your decision |
| Start at plug-in, or wait for a not-before time | Step 2 | Your decision |
| Safe mode: minimum current or pause | Step 2 | Your decision |
| Thermostat setback, and whether heat pumps count | Step 2 | Your decision |
| Default hour budget, or always entered by the user | Step 3 | Your decision |
| How the Docker instance gets its test user, and where the stand-in charger lives | Step 4 | A short trial in step 4 |
| Who runs the real-home tests, and on which home | Step 5 | Your decision. **Decided 2026-12-15:** the owner, on the home the probes ran on |
| Oldest Home Assistant supported | Step 5 | Your decision. **Decided 2026-12-15:** 2026.10, the oldest release the level 3 test package runs on; 2026.2 is dropped |
| Chargers other than Easee | Step 5 | Your decision. **Decided 2026-12-15:** a type per charger (G1). Version 1 ships the Easee type and a generic one, whose current is a writable number entity, with no safety net and no phase switching |

## Repository layout

The addon is named Headroom, so the integration's domain and folder are both headroom. The control logic ships inside that folder, so HACS installs it, but it stays free of Home Assistant imports.

```
custom_components/headroom/
    core/            control logic, no Home Assistant imports
    chargers/        one module pair per charger type (G1): <type>_actions.py, with no
                     Home Assistant imports, says what the type can do and turns commands
                     into actions (the simulator uses it too); <type>.py reads the charger
                     and holds its setup fields; registry.py lists the types
    ...              setup flow, entities, the meter, load and thermostat readers
    frontend/        the status card
simulator/           simulated devices, scenario reader, recorder
scenarios/           one file per scenario
tests/unit/          level 1
tests/simulation/    level 2
tests/homeassistant/ level 3
tests/docker/        level 4, with the stand-in Easee integration
tools/probe/         real-charger probe script, level 5
probe/custom_components/head_probe/  throwaway Home Assistant probe; HACS installed it during step 0, by hand since step 5
```

## Open points

- [ ] No dates and no people are assigned to the steps.
