// Headroom probe test card (Q8). Throwaway. Shows one entity and tells the probe it rendered.
class HeadroomProbeCard extends HTMLElement {
  setConfig(config) { this._config = config; }
  set hass(hass) {
    const id = this._config.entity || "sensor.headroom_probe_projected_hour_use";
    const s = hass.states[id];
    this.innerHTML = `<ha-card header="Headroom probe"><div class="card-content">${s ? `${s.state} ${s.attributes.unit_of_measurement || ""}` : `${id} not found`}</div></ha-card>`;
    if (!this._told) {
      this._told = true;
      hass.callWS({ type: "fire_event", event_type: "headroom_probe_card_loaded", event_data: { entity: id, agent: navigator.userAgent.slice(0, 120) } }).catch(() => {});
    }
  }
  getCardSize() { return 1; }
  static getStubConfig() { return { entity: "sensor.headroom_probe_projected_hour_use" }; }
}
if (!customElements.get("headroom-probe-card")) customElements.define("headroom-probe-card", HeadroomProbeCard);
window.customCards = window.customCards || [];
if (!window.customCards.some((c) => c.type === "headroom-probe-card")) {
  window.customCards.push({ type: "headroom-probe-card", name: "Headroom probe card", description: "Throwaway test card from the Headroom probe (Q8)", preview: true });
}
