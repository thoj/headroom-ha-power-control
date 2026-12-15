"""Form fields shared by the setup flows and the charger types (E3)."""

from __future__ import annotations

from collections.abc import Mapping

from homeassistant.core import HomeAssistant
from homeassistant.helpers import selector as sel


def number_field(
    low: float, high: float, step: float = 1, unit: str | None = None, box: bool = True
) -> sel.NumberSelector:
    config = sel.NumberSelectorConfig(min=low, max=high, step=step)
    if unit:
        config["unit_of_measurement"] = unit
    if box:
        config["mode"] = sel.NumberSelectorMode.BOX
    return sel.NumberSelector(config)


def select_field(
    options: list[str] | list[sel.SelectOptionDict], key: str | None
) -> sel.SelectSelector:
    config = sel.SelectSelectorConfig(options=options, mode=sel.SelectSelectorMode.DROPDOWN)
    if key:
        config["translation_key"] = key
    return sel.SelectSelector(config)


def sensors_with_unit(hass: HomeAssistant, units: Mapping[str, float]) -> list[str]:
    return sorted(
        s.entity_id
        for s in hass.states.async_all("sensor")
        if s.attributes.get("unit_of_measurement") in units
    )


def entity_picker(
    hass: HomeAssistant,
    units: Mapping[str, float] | None = None,
    device_class: str | None = None,
    domain: str = "sensor",
    multiple: bool = False,
) -> sel.EntitySelector:
    """A picker that offers only entities that fit (E3).

    A device class filter alone hides sensors with the right unit but no device class (the
    probe found such sensors), so the offer is every sensor whose unit fits, when there is any.
    """
    config = sel.EntitySelectorConfig(domain=domain, multiple=multiple)
    if units is not None and (fitting := sensors_with_unit(hass, units)):
        config["include_entities"] = fitting
    elif device_class is not None:
        config["device_class"] = device_class
    return sel.EntitySelector(config)


def unit_ok(hass: HomeAssistant, entity_id: str | None, units: Mapping[str, float]) -> bool:
    if not entity_id:
        return True
    state = hass.states.get(entity_id)
    return state is not None and state.attributes.get("unit_of_measurement") in units
