// The status card draws what Headroom's entities say (D3 to D7). Run: node --test tests/card/*.test.mjs
import { test } from "node:test";
import assert from "node:assert/strict";
import { STYLE, esc, findEntities, model, render, texts } from "../../custom_components/headroom/frontend/headroom-card.js";

const NOW = new Date("2026-01-15T17:38:00Z");

function entity(device, key) {
  return { platform: "headroom", device_id: device, translation_key: key };
}

/** A limiting hour like the mockup: Garage on track, Carport at risk, two items shed. */
function hass({ language = "en", status = "limiting", chargeNow = "off", extra = {} } = {}) {
  const e = {
    "sensor.headroom_status": entity("home", "status"),
    "sensor.headroom_energy_this_hour": entity("home", "energy_this_hour"),
    "sensor.headroom_projected_hour_use": entity("home", "projected_hour_use"),
    "sensor.headroom_effective_hour_budget": entity("home", "effective_hour_budget"),
    "sensor.headroom_hour_ends": entity("home", "hour_ends"),
    "sensor.headroom_last_action": entity("home", "last_action"),
    "switch.headroom_control": entity("home", "master"),
    "sensor.garage_state": entity("garage", "charger_state"),
    "sensor.garage_allocated_current": entity("garage", "allocated_current"),
    "sensor.garage_phases": entity("garage", "phases"),
    "switch.garage_charge_now": entity("garage", "charge_now"),
    "sensor.carport_state": entity("carport", "charger_state"),
    "sensor.carport_allocated_current": entity("carport", "allocated_current"),
    "sensor.carport_phases": entity("carport", "phases"),
    "switch.carport_charge_now": entity("carport", "charge_now"),
    "sensor.tesla_state_of_charge": entity("tesla", "state_of_charge"),
    "sensor.tesla_soc_source": entity("tesla", "soc_source"),
    "number.tesla_target_charge": entity("tesla", "target_charge"),
    "sensor.tesla_finish_time": entity("tesla", "finish_time"),
    "sensor.tesla_deadline": entity("tesla", "deadline"),
    "sensor.leaf_state_of_charge": entity("leaf", "state_of_charge"),
    "sensor.leaf_soc_source": entity("leaf", "soc_source"),
    "number.leaf_target_charge": entity("leaf", "target_charge"),
    "sensor.leaf_deadline": entity("leaf", "deadline"),
    "binary_sensor.water_heater_shed": entity("heater", "shed"),
    "binary_sensor.bathroom_turned_down": entity("bathroom", "turned_down"),
    "sensor.bathroom_restore_target": entity("bathroom", "restore_target"),
    "binary_sensor.dryer_shed": entity("dryer", "shed"),
    "sensor.easee_power": { platform: "easee", device_id: "garage", translation_key: "power" },
  };
  const s = (state, attributes = {}) => ({ state, attributes, last_updated: "x" });
  const states = {
    "sensor.headroom_status": s(status),
    "sensor.headroom_energy_this_hour": s("3.1"),
    "sensor.headroom_projected_hour_use": s("4.8"),
    "sensor.headroom_effective_hour_budget": s("5.0"),
    "sensor.headroom_hour_ends": s("2026-01-15T18:00:00+00:00"),
    "sensor.headroom_last_action": s("Garage reduced from 16 A to 10 A: projected 5.3 kWh against a budget of 5.0", {
      log: [{ at: "2026-01-15T17:42:00+00:00", reason: "Garage reduced", sent: true }],
    }),
    "switch.headroom_control": s("on"),
    "sensor.garage_state": s("charging", { car_device_id: "tesla" }),
    "sensor.garage_allocated_current": s("10"),
    "sensor.garage_phases": s("3"),
    "switch.garage_charge_now": s(chargeNow),
    "sensor.carport_state": s("limited", { car_device_id: "leaf" }),
    "sensor.carport_allocated_current": s("6"),
    "sensor.carport_phases": s("1"),
    "switch.carport_charge_now": s("off"),
    "sensor.tesla_state_of_charge": s("62.4"),
    "sensor.tesla_soc_source": s("real"),
    "number.tesla_target_charge": s("80.0"),
    "sensor.tesla_finish_time": s("2026-01-16T04:30:00+00:00"),
    "sensor.tesla_deadline": s("on_track", { ready_by: "2026-01-16T07:00:00+00:00" }),
    "sensor.leaf_state_of_charge": s("45"),
    "sensor.leaf_soc_source": s("assumed"),
    "number.leaf_target_charge": s("80"),
    "sensor.leaf_deadline": s("at_risk", { ready_by: "2026-01-16T07:00:00+00:00" }),
    "binary_sensor.water_heater_shed": s("on"),
    "binary_sensor.bathroom_turned_down": s("on"),
    "sensor.bathroom_restore_target": s("21.0"),
    "binary_sensor.dryer_shed": s("off"),
    ...extra,
  };
  const labels = {
    limiting: { en: "Limiting", nb: "Begrenser" }, charging: { en: "Charging", nb: "Lader" },
    limited: { en: "Limited", nb: "Begrenset" }, on_track: { en: "On track", nb: "I rute" },
    at_risk: { en: "At risk", nb: "I fare" }, over_budget: { en: "Over budget", nb: "Over budsjett" },
  };
  return {
    entities: e,
    states,
    devices: {
      home: { name: "Headroom" }, garage: { name: "Garage" }, carport: { name: "Carport", name_by_user: null },
      tesla: { name: "Tesla" }, leaf: { name: "Leaf" }, heater: { name: "Water heater" },
      bathroom: { name: "Bathroom floor" }, dryer: { name: "Dryer" },
    },
    locale: { language },
    config: { time_zone: "UTC" },
    formatEntityState: (st) => labels[st.state]?.[language] ?? st.state,
  };
}

test("D3 the hour: used, projected and budget, with the time left", () => {
  const m = model(hass(), {}, NOW);
  assert.equal(m.hour.minutesLeft, 22);
  assert.deepEqual([m.hour.usedText, m.hour.projectedText, m.hour.budgetText], ["3.1", "4.8", "5.0"]);
  const html = render(m, texts(hass()));
  assert.match(html, /22 min left/);
  assert.match(html, /aria-label="3.1 kWh used and 4.8 kWh projected, against a budget of 5.0 kWh"/);
  assert.match(html, /class="marker" style="left:87.0%"/); // 5.0 of 5.75
});

test("D4 the status in one word, coloured from the theme", () => {
  const html = render(model(hass(), {}, NOW), texts(hass()));
  assert.match(html, /--chip:var\(--warning-color, var\(--primary-color\)\)">Limiting</);
  const over = render(model(hass({ status: "over_budget" }), {}, NOW), texts(hass()));
  assert.match(over, /--error-color.*>Over budget</s);
});

test("D5 one row per charger: state, limit, phases, the car's charge, deadline and finish", () => {
  const m = model(hass(), {}, NOW);
  assert.deepEqual(m.chargers.map((c) => c.name), ["Carport", "Garage"]);
  const garage = m.chargers[1];
  assert.equal(garage.line, "Charging · 10 A · 3 phase");
  assert.equal(garage.carLine, "62 % of 80 % · done 04:30");
  assert.equal(garage.deadlineText, "On track");
  const carport = m.chargers[0];
  assert.equal(carport.line, "Limited · 6 A · 1 phase");
  assert.equal(carport.carLine, "45 % assumed · ready by 07:00");
  assert.equal(carport.deadline, "at_risk");
});

test("D9 charge now and the master switch are buttons that say their state", () => {
  const html = render(model(hass({ chargeNow: "on" }), {}, NOW), texts(hass()));
  assert.match(html, /data-toggle="switch.garage_charge_now"\s+aria-pressed="true">Charge now/);
  assert.match(html, /data-toggle="switch.carport_charge_now"\s+aria-pressed="false">Charge now/);
  assert.match(html, /data-toggle="switch.headroom_control"\s+aria-pressed="true" aria-label="Headroom control is on"/);
});

test("D6 the loads shed and thermostats turned down right now", () => {
  const m = model(hass(), {}, NOW);
  assert.deepEqual(m.shed, [
    { name: "Bathroom floor", detail: "down, back to 21 °C" },
    { name: "Water heater", detail: "off" },
  ]); // the dryer is not shed
  const hidden = render(model(hass(), { show_shed: false }, NOW), texts(hass()));
  assert.doesNotMatch(hidden, /Shed now/);
});

test("D7 the last action in the log's words, with its time", () => {
  const html = render(model(hass(), {}, NOW), texts(hass()));
  assert.match(html, /Last action · 17:42/);
  assert.match(html, /Garage reduced from 16 A to 10 A: projected 5.3 kWh against a budget of 5.0/);
});

test("D2 only Headroom's entities are read", () => {
  const devices = findEntities(hass());
  assert.equal(devices.garage.power, undefined); // the Easee entity on the same device
  assert.equal(devices.garage.charger_state, "sensor.garage_state");
});

test("N7 Norwegian texts", () => {
  const h = hass({ language: "nb" });
  const html = render(model(h, {}, NOW), texts(h));
  assert.match(html, /Denne timen/);
  assert.match(html, /22 min igjen/);
  assert.match(html, />Begrenser</);
  assert.match(html, /Lader · 10 A · 3 faser/);
  assert.match(html, /Begrenset · 6 A · 1 fase/);
  assert.match(html, /3,1 kWh/); // Norwegian decimal comma
  assert.match(html, /Lad nå/);
});

test("names are escaped, and unknown values do not break the card", () => {
  const h = hass({ extra: { "sensor.headroom_projected_hour_use": { state: "unavailable", attributes: {} } } });
  h.devices.garage.name_by_user = "<b>Garage</b>";
  const html = render(model(h, { title: "My & home" }, NOW), texts(h));
  assert.match(html, /&lt;b&gt;Garage&lt;\/b&gt;/);
  assert.match(html, /My &amp; home/);
  assert.match(html, /– kWh/);
  assert.equal(esc(`"'`), "&quot;&#39;");
});

test("with no Headroom entities the card says so", () => {
  const h = { entities: {}, states: {}, locale: { language: "en" } };
  assert.equal(model(h, {}, NOW), null);
  assert.match(render(null, texts(h)), /Headroom is not set up/);
});

test("D8 colours come from the dashboard theme, and nothing is wider than a phone", () => {
  // Every colour is a theme variable; a hex value only as a variable's fallback.
  const withoutFallbacks = STYLE.replace(/var\([^()]*(\([^()]*\))?[^()]*\)/g, "");
  assert.doesNotMatch(withoutFallbacks, /#[0-9a-f]{3,8}\b/i);
  assert.match(STYLE, /var\(--primary-text-color\)/);
  assert.match(STYLE, /var\(--divider-color\)/);
  // No fixed width above a button's: the card fills what the dashboard gives it.
  for (const [, px] of STYLE.matchAll(/(?<![-\w])width:\s*(\d+)px/g)) {
    assert.ok(Number(px) <= 52, `fixed width ${px}px`);
  }
  const html = render(model(hass(), {}, NOW), texts(hass()));
  assert.doesNotMatch(html, /#[0-9a-f]{6}/i);
});

test("O12 a limit set by another service in the last 24 hours shows on the charger", () => {
  const change = (at) => ({ at, from_a: 10, to_a: 13, sent_a: 10, status: "charging" });
  const recent = hass({
    extra: {
      "sensor.garage_state": {
        state: "charging",
        attributes: { car_device_id: "tesla", limit_changes_by_others: [change("2026-01-15T17:20:00+00:00")] },
      },
    },
  });
  assert.match(render(model(recent, {}, NOW), texts(recent)), /class="line warning">Limit set to 13 A by another service at 17:20</);
  const old = hass({
    extra: {
      "sensor.garage_state": {
        state: "charging",
        attributes: { car_device_id: "tesla", limit_changes_by_others: [change("2026-01-14T17:20:00+00:00")] },
      },
    },
  });
  assert.equal(model(old, {}, NOW).chargers[1].othersLine, null);
  assert.equal(model(hass(), {}, NOW).chargers[1].othersLine, null);
});
