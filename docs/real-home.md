# Going live on the real home (step 5)

A checklist for putting Headroom on the home the probes ran on: two Easee Home chargers, Høyre
and Venstre, on one 20 A circuit (522981), an amsleser.no Pow-K+ reader, and Tibber as the
chargers' operator. It follows step 5 of [the implementation plan](Implementation.md) and the
three live steps in [the Testing tab](Testing.md). Tick each box as you go; note anything odd
with the time, so the log and the history can be matched up later.

The safety rules of level 5 hold throughout: a person is around while control is on, Headroom
never touches the two maximum limits, and the master switch turns everything back.

## 0. Before installing

- [ ] If you still need the probe for the open step 0 work, copy
      `probe/custom_components/head_probe/` into `config/custom_components/` by hand. Updating
      the repository in HACS replaces the probe with Headroom.
- [ ] In the Easee integration, enable the charger entities it leaves disabled that Headroom
      reads: **reason for no current** and **current**, on both chargers. (Status, power,
      dynamic charger limit and online are on already.)
- [ ] Leave Easee smart charging and Tibber as they are for the dry-run week. Headroom sends
      nothing then, and its log of limit changes it did not make (O12) shows what they do.
- [ ] Note the month's tariff threshold (15 kWh on 2026-12-14) and the three peaks so far.

## 1. Install and set up in dry run (a week)

Order matters: Headroom may send setup actions as soon as it has a charger, so turn on dry run
before adding any.

- [ ] HACS > menu > **Custom repositories**: add
      `https://github.com/thoj/headroom-ha-power-control` as **Integration**, download
      **Headroom**, restart Home Assistant.
- [ ] Add the **Headroom** integration:
  - Import power: the reader's **Active import** (W).
  - Hour import: **Current hour used**. Its hour starts about 42 s after the clock hour;
    Headroom copes with that, and adds up the power itself until the counter has reset once.
  - Month threshold: **Tariff threshold**. Month peaks: **Current month peak 1, 2 and 3**,
    not Month max (that is their average).
  - Hour budget: the top of the step you want to stay in, for example 10 kWh.
- [ ] **Configure**: turn on **Dry run** and save. The status shows **Dry run**.
- [ ] Add the cars, then both chargers. On one circuit both chargers must have the same phase
      mode kind. Høyre is on Easee's automatic mode today; **Switchable** keeps it there and
      lets Headroom move the circuit between 1 and 3 phases, **3 phase** writes fixed 3 phase
      to both. Headroom writes the mode when control goes on, not in dry run.
- [ ] Add the status card to a dashboard, and check its numbers against the meter once.
- [ ] Each day: glance at the card and the **last action**. Over the week, note hours you know
      were heavy (cooking, sauna, both cars).
- [ ] At the end of the week, run the report and read it (see below).

### The dry-run report

`tools/dryrun_report.py` reads the week from Home Assistant's history and lists, per clock
hour, the import, Headroom's own figure for the hour, the budget, what each charger drew, how
long Headroom was limiting or shedding, and every action it would have taken. Make a long-lived
access token (your profile > Security), then:

```bash
HA_TOKEN=... .venv/bin/python tools/dryrun_report.py --url http://homeassistant.local:8123 --days 7 --out dryrun-week.md
```

Things to look for:

- **Headroom's figure against the meter** should be within a few tenths of a kWh. A larger gap
  means the meter entity or the hour counter is read wrongly.
- **Hours over the budget** should each have actions logged in that hour, and the reasons
  should make sense for what the house was doing.
- **Actions in quiet hours** point to a wrong setting: budget, margin, or a charger's entities.
- **Limit changes by others** (in the diagnostics download) show what Tibber and smart charging
  did. They have to stop before control goes on, or the charger runs in limits-only mode.

Send the report and the diagnostics download along if something looks wrong.

## 2. One charger, generous budget (a few days)

- [ ] Turn off Easee smart charging on both chargers, and Tibber's load balancing and smart
      charging, or plan for limits-only on that charger (step 4).
- [ ] **Exclude** the charger that should stay out (its **Excluded** switch).
- [ ] Set the hour budget well above normal use, for example 15 kWh.
- [ ] **Configure**: turn off **Dry run**. Watch the log: the phase mode and the offline limit
      go out once, then the safety net with its time to live.
- [ ] Check on the charger: the dynamic limit follows Headroom, and nothing else changes it.
- [ ] Try **Charge now** and the master switch once each, with a car plugged in.

## 3. Real budget, then loads and thermostats (a week)

- [ ] Lower the hour budget to the step you want, and include the second charger.
- [ ] Add the loads and thermostats, one at a time, and check each is turned back on.
- [ ] Run a week. The **Done** condition: no avoidable hour over the budget.

## 4. Limits-only with Tibber (a few days)

- [ ] Set one charger's control mode to **Limits only**, and let Tibber start and stop it.
- [ ] Check that Tibber's starts and stops still work, and that charging comes back when
      Headroom lifts a 0 A limit.

## 5. Level 5 probes on the release version

- [ ] Run the charger probes from the Testing tab again on the version to release, and correct
      the simulated charger (`simulator/easee.py`) where they differ.
