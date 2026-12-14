# Test plan

Testing runs in five levels. The first four are fully automated and need no real home. Only the fifth needs a real charger and a person.

## Test levels

| Level | What runs | Needs | Automated | When |
| --- | --- | --- | --- | --- |
| 1. Unit tests | Single calculations in the control logic | Python | Yes | Every change |
| 2. Simulation | Scenarios and random runs against a simulated house | Python | Yes | Every change, random runs nightly |
| 3. Home Assistant test framework | The addon inside an in-memory Home Assistant | Python | Yes | Every change |
| 4. Home Assistant in Docker | A real Home Assistant with MQTT and a stand-in charger | Docker | Yes | Every pull request, nightly against the beta |
| 5. Real charger | A real home, Easee charger and car | Hardware and a person | Partly | Before each release |

A level starts only when the one before it passes. A fault found at a high level gets a new test at the lowest level that can show it. Level 2 is described in Simulation.

## Level 1: unit tests

Unit tests prove each calculation on its own, and every must requirement has at least one test named after it.

- **Calculations covered:** projected hour use and headroom, tariff step from the three highest hours on three different days, dynamic budget and month rollover, power per ampere for each phase mode, split of headroom by priority, energy needed and deadline status, shed and restore order, the update limiter and time to live renewal.
- **Edge values:** exactly at the budget, zero headroom, a month with fewer than three days of data, the hour boundary, the change to and from summer time, one charger with no car.
- **Naming:** a test carries the requirement it proves, for example `test_B7_three_peaks_on_different_days`.
- **Traceability:** a script lists every must requirement that has no test, and the build fails when the list is not empty.
- **Coverage:** at least 90 % of the lines in the control logic package.

## Level 3: Home Assistant test framework

The package pytest-homeassistant-custom-component runs the addon inside an in-memory Home Assistant, so no instance has to be installed. It offers the same test tools as Home Assistant's own tests and is updated daily, beta releases included ([project page](https://github.com/MatthewFlamm/pytest-homeassistant-custom-component)).

This level tests the part the simulator cannot see, which is the glue between the control logic and Home Assistant:

- **Setup:** the config flow accepts a valid setup, rejects missing entities, and each entity picker offers only sensors with a fitting unit.
- **Entities:** the entities for home, charger, car, load and thermostat exist, and changing a setting entity changes the behaviour.
- **Actions:** stand-in `easee` actions record every call. Tests check the action name, the target, the current and the time to live.
- **Forbidden actions:** the two maximum limit actions are never called.
- **Time:** tests move the clock forward to cross an hour boundary and a time to live renewal.
- **Bad input:** unavailable and unknown entity states lead to safe mode or a skipped device, never to an error.
- **Restart:** the addon is unloaded and loaded again, and its stored state comes back.
- **Dry run:** in dry-run mode no action is called.
- **Status card:** the card file is served and registered as a dashboard resource. A small JavaScript test feeds the card example states and checks what it draws.

## Level 4: Home Assistant in Docker

Testing against a real Home Assistant instance can be fully automated, as long as the instance is a throwaway one in Docker and the charger is a stand-in.

The test environment is started fresh for every run and has four parts:

- **Home Assistant:** the official container at a pinned version, started from a prepared config folder. The folder holds the addon, the stand-ins, and a test user with an access token.
- **MQTT broker:** a Mosquitto container. The test publishes the same discovery and state messages as an amsleser.no reader, so the meter entities are created the real way.
- **Stand-in Easee:** a small custom integration that takes the place of the real Easee integration. It offers the same actions and the status, power and limit entities, records every call, and counts down the time to live. Inside it runs the simulator's charger, circuit and car, so it behaves as the probes showed, and like a real charger it keeps its limits through a Home Assistant restart.
- **Loads and thermostats:** template switches and generic thermostats, both built into Home Assistant.

The tests are ordinary pytest tests that talk to the instance from outside:

1. Wait until Home Assistant answers on its API.
2. Set up the addon through its config flow, the same way the UI does.
3. Publish meter values over MQTT and plug in a simulated car on the stand-in charger.
4. Read entity states and the stand-in's call record through the API, and compare them with what is expected.
5. Restart the container and check that state is restored.

Home Assistant's REST API covers steps 2 and 4. Every request carries an access token, and actions are called with `POST /api/services/<domain>/<service>` ([REST API docs](https://developers.home-assistant.io/docs/api/rest/)). Writing a state through the API only changes what Home Assistant shows and does not reach a device. This is why the meter and charger are real stand-ins and not states written by the test.

A real instance runs in real time, so an hour cannot be skipped. Two things keep the run short:

- **Short window:** the addon has an advanced setting for the budget window length, and these tests set it to 2 minutes.
- **Fast charger:** the stand-in charger counts a minute of time to live as the window divided by 60, 2 s with the 2 minute window. The addon shortens its renewal in step (N9), so a safety net of 15 minutes runs out after 30 s once the addon stops.

This level proves what the lower levels cannot:

- The meter values travel the real path from MQTT to entity to addon.
- The addon installs and loads on an untouched Home Assistant, at the stable version and at the beta.
- A reduction reaches the charger within 15 seconds of real time.
- State survives a real restart.

Two ready-made checks run beside it: hassfest, which validates the integration's files, and the HACS validation. The whole level should finish in under 10 minutes.

## Level 5: real charger

Tests on a real charger can only be partly automated. A script can run the steps and read the results, but a person must plug in the car and watch.

The level 4 test runner is pointed at the real Home Assistant with its address and an access token. It calls the Easee actions, reads the entities and writes a report. Each probe answers one open question from the requirements.

| Probe | Steps | Answers |
| --- | --- | --- |
| Time to live unit | Set a circuit limit with time to live 2 and time the fallback | Minutes or seconds |
| Fallback when the addon stops | Set a time to live, stop the addon, watch the circuit limit | Whether the offline limit takes over |
| Charger limit expiry | Set a charger limit with time to live 1 | Whether the charger then draws more |
| Reboot and unplug | Reboot the charger, then unplug the cable | Which limits are reset |
| 6 A on 3 phases | Set 6 A with the charger in 3 phase mode | Whether it stays on 3 phases |
| Phase change during a session | Set phase 3 to 0 A in the circuit limit while charging, then restore it, in 3 phase mode and in auto mode | Which phase mode the method needs, whether the car keeps charging, and how long the change takes |
| Two chargers on one circuit | Give the chargers different limits | Whether the split follows the per-charger limits |
| Read-back delay | Set a limit and time the change in the reported limit | The wait needed before a re-send |
| Update rate | Send 20 changes in 10 minutes | Whether Easee refuses frequent updates |
| Tibber and limits together | Let Tibber start and stop charging for a few days while the addon sets limits in limits-only mode, including a 0 A limit | Whether Tibber's start and stop still work, and whether charging comes back when a 0 A limit is lifted |

These safety rules apply to every run on a real home:

- A person is present and the car is plugged in.
- The script uses only the dynamic limits and the phase mode. It never touches the two maximum limits.
- The script puts every setting back as it found it, also when a probe fails.

The addon then goes live in three steps:

1. **Dry run for a week.** The addon calculates and logs every action but sends nothing. The log is compared with what the house actually did.
2. **One charger, generous budget.** Control is switched on with a budget well above normal use.
3. **Real budget.** The budget is lowered to the wanted tariff step, and loads and thermostats are added.

What the probes find goes back into the simulated charger, so levels 2 to 4 keep matching the real one.

## When each level runs

| Trigger | What runs |
| --- | --- |
| Every change | Code style and type checks, levels 1 to 3, hassfest and HACS validation |
| Every pull request | Level 4 against the current stable Home Assistant |
| Every night | Level 4 against the Home Assistant beta, and 1,000 random simulation runs |
| Before a release | The level 5 probes on that version, and a week of dry run after larger changes |

A release needs every automated level green and the level 5 probes passed on the same version.

## Open points

- [x] What is the simplest way to give the Docker instance a test user and token: a prepared storage folder, or Home Assistant's onboarding API? **Decided, step 4 trial:** the onboarding API. A fresh instance answers in about 6 s, onboarding gives the user and an access token in 3 s more, and the token still works after a real restart. Nothing has to be prepared but `configuration.yaml`.
- [x] Should the stand-in Easee integration live in this repository, or be shared as its own project? **Decided, step 4:** in this repository, under `tests/docker/standin/`, as the repository layout in Implementation.md has it. It only has to match what Headroom uses.
- [x] Who owns the level 5 run before each release, and on which home? **Decided 2026-12-15:** the owner runs it on the home the step 0 probes ran on (two Easee Home chargers on one 20 A circuit, an amsleser.no Pow-K+ reader, Tibber as operator).

## Sources

- [pytest-homeassistant-custom-component](https://github.com/MatthewFlamm/pytest-homeassistant-custom-component)
- [Home Assistant developer docs: REST API](https://developers.home-assistant.io/docs/api/rest/)
- [Easee developer docs: Load balancing and dynamic current](https://developer.easee.com/docs/load-balancing)
- [Easee API reference: Set dynamic charger current](https://developer.easee.com/reference/charger_setdynamicchargercurrent)
