"""The charger types Home Assistant can set up (G1)."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from homeassistant.core import HomeAssistant

from . import charger_type
from .base import BoundCharger, ChargerDriver
from .easee import EaseeDriver
from .generic import GenericDriver

DRIVERS: Mapping[str, ChargerDriver] = {d.key: d for d in (EaseeDriver(), GenericDriver())}


def driver_for(data: Mapping[str, Any]) -> ChargerDriver:
    return DRIVERS[charger_type(data)]


def bind_charger(hass: HomeAssistant, data: Mapping[str, Any]) -> BoundCharger:
    """The charger of one subentry, of whatever type it is."""
    return driver_for(data).bind(hass, data)
