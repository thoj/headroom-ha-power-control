// Headroom status card (D1 to D10). Served and registered by the Headroom integration.
//
// It reads only Headroom's own entities (D2), found through the entity registry by platform
// and translation key, so it needs no entity settings. model() turns Home Assistant's state
// into what the card shows; render() turns that into HTML. Both are pure, so a test can feed
// them example states (tests/card). Colours come from the dashboard theme (D8).

const DOMAIN = "headroom";

const TEXT = {
  en: {
    this_hour: "This hour",
    min_left: (n) => `${n} min left`,
    used: "Used",
    projected: "Projected",
    budget: "Budget",
    chargers: "Chargers",
    shed_now: "Shed now",
    last_action: "Last action",
    charge_now: "Charge now",
    control_on: "Headroom control is on",
    control_off: "Headroom control is off",
    phase: (n) => `${n} phase`,
    of_target: (soc, target) => `${soc} % of ${target} %`,
    assumed: (soc) => `${soc} % assumed`,
    done_at: (t) => `done ${t}`,
    ready_by: (t) => `ready by ${t}`,
    turned_off: "off",
    back_to: (t) => `down, back to ${t} °C`,
    changed_by_others: (a, t) => `Limit set to ${a} A by another service at ${t}`,
    not_found: "Headroom is not set up, or its entities are not loaded yet.",
    bar: (u, p, b) => `${u} kWh used and ${p} kWh projected, against a budget of ${b} kWh`,
    title: "Title",
    show_shed: "Show shed loads and thermostats",
    show_last_action: "Show the last action",
  },
  nb: {
    this_hour: "Denne timen",
    min_left: (n) => `${n} min igjen`,
    used: "Brukt",
    projected: "Forventet",
    budget: "Budsjett",
    chargers: "Ladere",
    shed_now: "Koblet ut nå",
    last_action: "Siste handling",
    charge_now: "Lad nå",
    control_on: "Headroom-styring er på",
    control_off: "Headroom-styring er av",
    phase: (n) => `${n} ${n === 1 ? "fase" : "faser"}`,
    of_target: (soc, target) => `${soc} % av ${target} %`,
    assumed: (soc) => `${soc} % antatt`,
    done_at: (t) => `ferdig ${t}`,
    ready_by: (t) => `klar ${t}`,
    turned_off: "av",
    back_to: (t) => `senket, tilbake til ${t} °C`,
    changed_by_others: (a, t) => `Grensen satt til ${a} A av en annen tjeneste kl. ${t}`,
    not_found: "Headroom er ikke satt opp, eller entitetene er ikke lastet ennå.",
    bar: (u, p, b) => `${u} kWh brukt og ${p} kWh forventet, mot et budsjett på ${b} kWh`,
    title: "Tittel",
    show_shed: "Vis utkoblede laster og termostater",
    show_last_action: "Vis siste handling",
  },
};

// D4: the status word's colour, from the theme.
const STATUS_COLOR = {
  normal: "--success-color",
  limiting: "--warning-color",
  shedding: "--warning-color",
  over_budget: "--error-color",
  safe_mode: "--error-color",
  dry_run: "--info-color",
  off: "--disabled-color",
};
// O12: a limit change by another service is shown this long.
const OTHERS_SHOWN_MS = 24 * 3600 * 1000;

const DEADLINE_COLOR = {
  on_track: "--info-color",
  at_risk: "--warning-color",
  will_miss: "--error-color",
};

export function texts(hass) {
  const lang = (hass?.locale?.language || hass?.language || "en").slice(0, 2);
  return lang === "nb" || lang === "no" || lang === "nn" ? TEXT.nb : TEXT.en;
}

export function esc(value) {
  return String(value ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}

/** Headroom's entities grouped by device: { deviceId: { translationKey: entityId } }. */
export function findEntities(hass) {
  const devices = {};
  for (const [entityId, entry] of Object.entries(hass?.entities || {})) {
    if (entry.platform !== DOMAIN || !entry.translation_key) continue;
    const device = entry.device_id || "";
    (devices[device] ||= {})[entry.translation_key] = entityId;
  }
  return devices;
}

function usable(state) {
  return state && !["unavailable", "unknown", ""].includes(state.state);
}

function num(hass, entityId) {
  const state = hass.states[entityId];
  if (!usable(state)) return null;
  const value = Number(state.state);
  return Number.isFinite(value) ? value : null;
}

function formatted(hass, entityId) {
  const state = hass.states[entityId];
  if (!usable(state)) return null;
  return hass.formatEntityState ? hass.formatEntityState(state) : state.state;
}

function deviceName(hass, deviceId) {
  const device = hass.devices?.[deviceId];
  return device ? device.name_by_user || device.name || "" : "";
}

function clock(hass, iso) {
  if (!iso) return null;
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) return null;
  return new Intl.DateTimeFormat(hass.locale?.language || "en", {
    hour: "2-digit",
    minute: "2-digit",
    hourCycle: "h23",
    timeZone: hass.config?.time_zone || undefined,
  }).format(date);
}

function kwh(hass, value) {
  if (value === null) return "–";
  return new Intl.NumberFormat(hass.locale?.language || "en", {
    minimumFractionDigits: 1,
    maximumFractionDigits: 1,
  }).format(value);
}

/** What the card shows, from Home Assistant's state. ``now`` is a Date (for tests). */
export function model(hass, config = {}, now = new Date()) {
  const devices = findEntities(hass);
  const homeId = Object.keys(devices).find((d) => devices[d].status);
  if (homeId === undefined) return null;
  const home = devices[homeId];
  const t = texts(hass);
  const status = hass.states[home.status]?.state || "off";
  const masterState = hass.states[home.master];

  const used = num(hass, home.energy_this_hour);
  const projected = num(hass, home.projected_hour_use);
  const budget = num(hass, home.effective_hour_budget);
  const ends = hass.states[home.energy_this_hour]?.attributes?.hour_ends;
  const minutesLeft = ends
    ? Math.max(0, Math.round((new Date(ends).getTime() - now.getTime()) / 60000))
    : null;

  const chargers = [];
  const shed = [];
  for (const [deviceId, keys] of Object.entries(devices)) {
    if (keys.charger_state) {
      const stateObj = hass.states[keys.charger_state];
      const carDevice = stateObj?.attributes?.car_device_id;
      const car = carDevice ? devices[carDevice] || {} : {};
      const deadline = hass.states[car.deadline]?.state;
      const real = hass.states[car.soc_source]?.state === "real";
      const soc = num(hass, car.state_of_charge);
      const target = num(hass, car.target_charge);
      const finish = hass.states[car.energy_needed]?.attributes?.finish;
      const readyBy = hass.states[car.deadline]?.attributes?.ready_by;
      let carLine = null;
      if (soc !== null) {
        const socText = Math.round(soc);
        if (real && target !== null) {
          carLine = t.of_target(socText, Math.round(target));
          if (finish) carLine += ` · ${t.done_at(clock(hass, finish))}`;
        } else {
          carLine = t.assumed(socText);
          if (readyBy) carLine += ` · ${t.ready_by(clock(hass, readyBy))}`;
        }
      }
      const change = stateObj?.attributes?.limit_changes_by_others?.[0];
      const changedAt = change ? new Date(change.at).getTime() : NaN;
      const othersLine =
        now.getTime() - changedAt <= OTHERS_SHOWN_MS
          ? t.changed_by_others(change.to_a, clock(hass, change.at))
          : null;
      const amps = num(hass, keys.allocated_current);
      const phases = num(hass, keys.phases);
      chargers.push({
        name: deviceName(hass, deviceId),
        state: formatted(hass, keys.charger_state) || "",
        line: [
          formatted(hass, keys.charger_state),
          amps === null ? null : `${amps} A`,
          phases === null ? null : t.phase(phases),
        ]
          .filter(Boolean)
          .join(" · "),
        carLine,
        othersLine,
        deadline: deadline && deadline !== "no_plan" ? deadline : null,
        deadlineText: deadline && deadline !== "no_plan" ? formatted(hass, car.deadline) : null,
        chargeNow: keys.charge_now
          ? { entity: keys.charge_now, on: hass.states[keys.charge_now]?.state === "on" }
          : null,
      });
    }
    if (keys.shed && hass.states[keys.shed]?.state === "on") {
      shed.push({ name: deviceName(hass, deviceId), detail: t.turned_off });
    }
    if (keys.turned_down && hass.states[keys.turned_down]?.state === "on") {
      const back = num(hass, keys.restore_target);
      shed.push({
        name: deviceName(hass, deviceId),
        detail: back === null ? "" : t.back_to(back),
      });
    }
  }
  chargers.sort((a, b) => a.name.localeCompare(b.name));
  shed.sort((a, b) => a.name.localeCompare(b.name));

  const last = hass.states[home.last_action];
  const lastAt = last?.attributes?.log?.[0]?.at;
  return {
    title: config.title || "Headroom",
    status,
    statusText: formatted(hass, home.status) || status,
    master: masterState ? { entity: home.master, on: masterState.state === "on" } : null,
    hour: {
      used,
      projected,
      budget,
      usedText: kwh(hass, used),
      projectedText: kwh(hass, projected),
      budgetText: kwh(hass, budget),
      minutesLeft,
    },
    chargers,
    shed,
    showShed: config.show_shed !== false,
    showLast: config.show_last_action !== false,
    last: usable(last) ? { text: last.state, at: clock(hass, lastAt) } : null,
  };
}

function bar(m, t) {
  const { used, projected, budget } = m.hour;
  const top = Math.max(budget || 0, projected || 0, used || 0) * 1.15 || 1;
  const pct = (v) => Math.min(100, Math.max(0, ((v || 0) / top) * 100)).toFixed(1);
  const label = t.bar(m.hour.usedText, m.hour.projectedText, m.hour.budgetText);
  return `
    <div class="bar" role="img" aria-label="${esc(label)}">
      <div class="fill projected" style="width:${pct(projected)}%"></div>
      <div class="fill used" style="width:${pct(used)}%"></div>
      ${budget === null ? "" : `<div class="marker" style="left:${pct(budget)}%"></div>`}
    </div>`;
}

function chip(text, colorVar) {
  return `<span class="chip" style="--chip:var(${colorVar}, var(--primary-color))">${esc(text)}</span>`;
}

/** The card's HTML for a model. */
export function render(m, t) {
  if (m === null) return `<ha-card><div class="empty">${esc(t.not_found)}</div></ha-card>`;
  const master = m.master
    ? `<button class="toggle ${m.master.on ? "on" : ""}" data-toggle="${esc(m.master.entity)}"
         aria-pressed="${m.master.on}" aria-label="${esc(m.master.on ? t.control_on : t.control_off)}">
         <span class="track"><span class="knob"></span></span></button>`
    : "";
  const chargers = m.chargers
    .map(
      (c) => `
      <div class="charger">
        <div class="info">
          <div class="name">${esc(c.name)}${
            c.deadline ? chip(c.deadlineText || c.deadline, DEADLINE_COLOR[c.deadline]) : ""
          }</div>
          <div class="line">${esc(c.line)}</div>
          ${c.carLine ? `<div class="line secondary">${esc(c.carLine)}</div>` : ""}
          ${c.othersLine ? `<div class="line warning">${esc(c.othersLine)}</div>` : ""}
        </div>
        ${
          c.chargeNow
            ? `<button class="action ${c.chargeNow.on ? "on" : ""}" data-toggle="${esc(c.chargeNow.entity)}"
                 aria-pressed="${c.chargeNow.on}">${esc(t.charge_now)}</button>`
            : ""
        }
      </div>`,
    )
    .join("");
  const shed =
    m.showShed && m.shed.length
      ? `<div class="divider"></div>
         <section><h2>${esc(t.shed_now)}</h2>${m.shed
           .map(
             (s) =>
               `<div class="row"><span>${esc(s.name)}</span><span class="secondary">${esc(s.detail)}</span></div>`,
           )
           .join("")}</section>`
      : "";
  const last =
    m.showLast && m.last
      ? `<div class="divider"></div>
         <section><h2>${esc(t.last_action)}${m.last.at ? ` · ${esc(m.last.at)}` : ""}</h2>
         <p>${esc(m.last.text)}</p></section>`
      : "";
  return `
    <ha-card>
      <div class="card">
        <div class="header">
          <h1>${esc(m.title)}</h1>
          ${chip(m.statusText, STATUS_COLOR[m.status] || "--primary-color")}
          ${master}
        </div>
        <section>
          <div class="row"><span class="strong">${esc(t.this_hour)}</span>
            <span class="secondary">${m.hour.minutesLeft === null ? "" : esc(t.min_left(m.hour.minutesLeft))}</span></div>
          ${bar(m, t)}
          <div class="figures">
            <div><span class="big">${esc(m.hour.usedText)} kWh</span><span class="key"><i class="swatch used"></i>${esc(t.used)}</span></div>
            <div><span class="big">${esc(m.hour.projectedText)} kWh</span><span class="key"><i class="swatch projected"></i>${esc(t.projected)}</span></div>
            <div><span class="big">${esc(m.hour.budgetText)} kWh</span><span class="key"><i class="swatch budget"></i>${esc(t.budget)}</span></div>
          </div>
        </section>
        ${
          m.chargers.length
            ? `<div class="divider"></div><section><h2>${esc(t.chargers)}</h2>${chargers}</section>`
            : ""
        }
        ${shed}
        ${last}
      </div>
    </ha-card>`;
}

export const STYLE = `
  :host { display: block; }
  .card { padding: 16px; display: flex; flex-direction: column; gap: 16px;
    color: var(--primary-text-color); font-family: var(--ha-font-family-body, inherit); }
  .header { display: flex; align-items: center; gap: 10px; }
  h1 { margin: 0; font-size: 20px; line-height: 28px; font-weight: 600; }
  h2 { margin: 0; font-size: 14px; line-height: 20px; font-weight: 600; color: var(--secondary-text-color); }
  p { margin: 0; font-size: 14px; line-height: 20px; }
  section { display: flex; flex-direction: column; gap: 10px; }
  .row { display: flex; justify-content: space-between; gap: 12px; font-size: 14px; line-height: 20px; }
  .strong { font-weight: 600; }
  .secondary { color: var(--secondary-text-color); }
  .divider { height: 1px; background: var(--divider-color); }
  .chip { font-size: 12px; line-height: 16px; font-weight: 600; padding: 2px 8px; border-radius: 10px;
    margin-left: 8px; color: var(--primary-text-color);
    background: color-mix(in srgb, var(--chip) 25%, transparent); white-space: nowrap; }
  .header .chip { margin-left: 0; padding: 4px 10px; }
  .bar { position: relative; height: 14px; border-radius: 7px; margin: 4px 0;
    background: var(--secondary-background-color); }
  .fill { position: absolute; left: 0; top: 0; bottom: 0; border-radius: 7px; }
  .fill.used, .swatch.used { background: var(--primary-color); }
  .fill.projected, .swatch.projected { background: color-mix(in srgb, var(--primary-color) 40%, transparent); }
  .marker { position: absolute; top: -4px; bottom: -4px; width: 2px; background: var(--primary-text-color); }
  .figures { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 8px; }
  .figures > div { display: flex; flex-direction: column; gap: 2px; }
  .big { font-size: 18px; line-height: 24px; font-weight: 600; }
  .key { display: flex; align-items: center; gap: 6px; font-size: 12px; line-height: 16px;
    color: var(--secondary-text-color); }
  .swatch { width: 10px; height: 10px; border-radius: 3px; }
  .swatch.budget { width: 2px; height: 12px; border-radius: 0; background: var(--primary-text-color); }
  .charger { display: flex; align-items: center; gap: 12px; }
  .info { flex-grow: 1; min-width: 0; display: flex; flex-direction: column; gap: 2px; }
  .name { font-size: 16px; line-height: 24px; font-weight: 600; display: flex; align-items: center; flex-wrap: wrap; }
  .line { font-size: 14px; line-height: 20px; }
  .line.warning { color: var(--warning-color); }
  button { font-family: inherit; cursor: pointer; }
  .action { flex-shrink: 0; min-height: 44px; padding: 0 14px; border-radius: 8px; font-size: 14px;
    font-weight: 500; border: 1px solid var(--primary-color); color: var(--primary-color);
    background: transparent; }
  .action.on { background: var(--primary-color); color: var(--text-primary-color, #fff); }
  .toggle { margin-left: auto; width: 52px; height: 44px; padding: 0; border: 0; background: none;
    display: flex; align-items: center; justify-content: flex-end; }
  .track { width: 44px; height: 24px; box-sizing: border-box; padding: 2px; border-radius: 12px;
    background: var(--disabled-color, #bdbdbd); display: flex; justify-content: flex-start; }
  .toggle.on .track { background: var(--primary-color); justify-content: flex-end; }
  .knob { width: 20px; height: 20px; border-radius: 10px; background: var(--card-background-color, #fff); }
  button:focus-visible { outline: 2px solid var(--primary-color); outline-offset: 2px; }
  .empty { padding: 16px; color: var(--secondary-text-color); }
`;

/** The parts of the state that change what the card shows. */
function signature(hass, config) {
  const ids = Object.values(findEntities(hass)).flatMap((keys) => Object.values(keys));
  const parts = ids.map((id) => {
    const s = hass.states[id];
    return s ? `${id}=${s.state}@${s.last_updated}` : id;
  });
  return `${hass.locale?.language}|${JSON.stringify(config)}|${parts.join(",")}`;
}

if (typeof HTMLElement !== "undefined" && typeof customElements !== "undefined") {
  class HeadroomCard extends HTMLElement {
    setConfig(config) {
      this._config = { ...(config || {}) };
      this._signature = null;
      this._update();
    }

    set hass(hass) {
      this._hass = hass;
      this._update();
    }

    connectedCallback() {
      // Keep the time left current between state changes.
      this._timer = setInterval(() => {
        this._signature = null;
        this._update();
      }, 30000);
    }

    disconnectedCallback() {
      clearInterval(this._timer);
    }

    _update() {
      if (!this._hass || !this._config) return;
      const sig = signature(this._hass, this._config);
      if (sig === this._signature) return;
      this._signature = sig;
      if (!this.shadowRoot) {
        this.attachShadow({ mode: "open" });
        this.shadowRoot.addEventListener("click", (event) => this._click(event));
      }
      const t = texts(this._hass);
      this.shadowRoot.innerHTML = `<style>${STYLE}</style>${render(model(this._hass, this._config), t)}`;
    }

    _click(event) {
      const button = event.target.closest("[data-toggle]");
      if (!button || !this._hass) return;
      this._hass.callService("switch", "toggle", { entity_id: button.dataset.toggle });
    }

    getCardSize() {
      return 6;
    }

    getGridOptions() {
      return { columns: 12, min_columns: 6 };
    }

    static getStubConfig() {
      return {};
    }

    // D10: Home Assistant draws the visual editor from this schema.
    static getConfigForm() {
      return {
        schema: [
          { name: "title", selector: { text: {} } },
          { name: "show_shed", selector: { boolean: {} }, default: true },
          { name: "show_last_action", selector: { boolean: {} }, default: true },
        ],
        computeLabel: (schema) => {
          const lang = document.querySelector("home-assistant")?.hass?.locale?.language;
          return texts({ locale: { language: lang } })[schema.name] || schema.name;
        },
      };
    }
  }

  if (!customElements.get("headroom-card")) {
    customElements.define("headroom-card", HeadroomCard);
  }
  window.customCards = window.customCards || [];
  if (!window.customCards.some((c) => c.type === "headroom-card")) {
    window.customCards.push({
      type: "headroom-card",
      name: "Headroom",
      description: "The hour budget, chargers, shed loads and the last action.",
      preview: true,
      documentationURL: "https://github.com/thoj/headroom-ha-power-control",
    });
  }
}
