"""A stand-in amsleser.no reader: the same MQTT discovery and state messages as its firmware.

Taken from the open firmware (github.com/UtilitechAS/amsreader-firmware, src/mqtt:
HomeAssistantStatic.h, hadiscover.json, ha1.json): one retained discovery message per sensor
at ``homeassistant/sensor/<uid>_<key>/config`` with abbreviated keys, and state as JSON on
``<topic>/power`` (active import) and ``<topic>/realtime`` (this hour, threshold, peaks).
Home Assistant's MQTT integration then makes the meter entities the real way (Testing.md).

The import power is the house load the test sets plus whatever the stand-in charger draws,
read back from Home Assistant, so a reduction shows on the meter as it would in a home.
"""

from __future__ import annotations

import json
import threading
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

import paho.mqtt.client as mqtt

UID = "ams-level4"
TOPIC = "ams"
PREFIX = "homeassistant"
INTERVAL_S = 10.0  # The real reader sends a new value about every 10 s.

# key: (name, state topic, value path, unit, device class, state class, expire after)
SENSORS: dict[str, tuple[str, str, str, str, str, str | None, int]] = {
    "P": ("Active import", "/power", "P", "W", "power", "measurement", 30),
    "hour_use": (
        "Current hour used",
        "/realtime",
        "hour.use",
        "kWh",
        "energy",
        "total_increasing",
        120,
    ),
    "threshold": ("Tariff threshold", "/realtime", "threshold", "kWh", "energy", None, 120),
    "max": ("Month max", "/realtime", "max", "kWh", "energy", None, 120),
    "peaks0": ("Current month peak 1", "/realtime", "peaks[0]", "kWh", "energy", None, 4000),
    "peaks1": ("Current month peak 2", "/realtime", "peaks[1]", "kWh", "energy", None, 4000),
    "peaks2": ("Current month peak 3", "/realtime", "peaks[2]", "kWh", "energy", None, 4000),
}

# The entity ids Home Assistant makes from default_entity_id ("sensor.ams-level4_P").
POWER_ENTITY = "sensor.ams_level4_p"
HOUR_ENTITY = "sensor.ams_level4_hour_use"


def discovery(key: str) -> tuple[str, dict[str, Any]]:
    """The discovery topic and payload for one sensor, as the firmware builds them."""
    name, topic, path, unit, device_class, state_class, ttl = SENSORS[key]
    payload: dict[str, Any] = {
        "name": name,
        "stat_t": f"{TOPIC}{topic}",
        "avty_t": f"{TOPIC}/status",
        "uniq_id": f"{UID}_{key}",
        "default_entity_id": f"sensor.{UID}_{key}",
        "val_tpl": f"{{{{ value_json.{path} | is_defined }}}}",
        "expire_after": ttl,
        "dev": {
            "ids": [UID],
            "name": "AMS reader",
            "mdl": "Pow-K+ (level 4 stand-in)",
            "sw": "2.3.6",
            "mf": "amsleser.no",
            "cu": f"http://{UID}.local/",
        },
        "dev_cla": device_class,
        "unit_of_meas": unit,
    }
    if state_class:
        payload["stat_cla"] = state_class
    return f"{PREFIX}/sensor/{UID}_{key}/config", payload


class AmsReader:
    """Publishes the meter every ``interval`` seconds until stopped."""

    def __init__(
        self,
        host: str,
        port: int,
        charger_w: Callable[[], float],
        house_w: float = 3000.0,
        interval: float = INTERVAL_S,
    ) -> None:
        self.house_w = house_w
        self.charger_w = charger_w
        self.interval = interval
        self.hour_kwh = 0.0
        self.threshold = 15
        self.peaks = [15.6, 13.5, 15.6]
        self.published: list[tuple[datetime, float]] = []
        self._client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=UID)
        self._client.will_set(f"{TOPIC}/status", "offline", retain=True)
        self._client.connect(host, port)
        self._client.loop_start()
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._thread: threading.Thread | None = None

    def announce(self) -> None:
        """Discovery and availability, retained, as the reader sends them on connect."""
        for key in SENSORS:
            topic, payload = discovery(key)
            self._client.publish(topic, json.dumps(payload), retain=True).wait_for_publish(5)
        self._client.publish(f"{TOPIC}/status", "online", retain=True).wait_for_publish(5)

    def publish(self) -> float:
        """One meter frame: active import, then the realtime figures."""
        now = datetime.now(UTC)
        if self.published:
            last_at, last_w = self.published[-1]
            if last_at.hour != now.hour:
                self.hour_kwh = 0.0  # The reader's hour resets on the clock hour.
            else:
                self.hour_kwh += last_w / 1000 * (now - last_at).total_seconds() / 3600
        power = round(self.house_w + self.charger_w())
        stamp = now.strftime("%Y-%m-%dT%H:%M:%SZ")
        self._client.publish(f"{TOPIC}/power", json.dumps({"P": power, "t": stamp}))
        realtime = {
            "max": round(sum(self.peaks) / len(self.peaks), 1),
            "peaks": self.peaks,
            "threshold": self.threshold,
            "hour": {"use": round(self.hour_kwh, 3), "cost": 0, "produced": 0, "income": 0},
            "t": stamp,
        }
        self._client.publish(f"{TOPIC}/realtime", json.dumps(realtime))
        self.published.append((now, float(power)))
        return float(power)

    def set_house(self, watts: float) -> datetime:
        """Change the house load and publish at once. Returns when it was published."""
        self.house_w = watts
        self._wake.set()
        before = len(self.published)
        while len(self.published) == before:
            self._stop.wait(0.05)
        return self.published[before][0]

    def start(self) -> None:
        def run() -> None:
            while not self._stop.is_set():
                self.publish()
                self._wake.wait(self.interval)
                self._wake.clear()

        self._thread = threading.Thread(target=run, name="ams-reader", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()
        if self._thread:
            self._thread.join(5)
        self._client.loop_stop()
        self._client.disconnect()
