"""Timeline of charger and meter states, kept across restarts (two-car session).

Every state change of the watched Easee entities and of the meter power entity becomes one
compact sample [unix time, short entity id, state]. Unavailable and unknown are states too,
and each change into them is counted per entity, so the flapping question gets answered.
Samples live in a ring buffer that is written to its own store.
"""

from __future__ import annotations

import logging
from collections import Counter, deque
from collections.abc import Callable
from itertools import pairwise
from typing import Any

from homeassistant.const import STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .const import (
    BURST_WINDOW_S,
    DOMAIN,
    STORAGE_VERSION,
    TIMELINE_CAP,
    TIMELINE_SAVE_DELAY_S,
)

_LOGGER = logging.getLogger(__name__)

UNUSABLE = frozenset({STATE_UNAVAILABLE, STATE_UNKNOWN})
MARKER = "probe"  # short id of the probe's own start and stop markers
FLAP_EVENTS_KEPT = 100
SPLIT_TESTS_KEPT = 10

type Sample = list[Any]  # [unix time, short id, state]


def timeline_store_key(entry_id: str) -> str:
    """Return the store key of the timeline."""
    return f"{DOMAIN}.{entry_id}.timeline"


class Timeline:
    """Bounded, persisted list of state samples, plus unavailable counts per entity."""

    def __init__(self, hass: HomeAssistant, entry_id: str) -> None:
        """Create empty. Call async_load before use."""
        self.hass = hass
        self.store: Store[dict[str, Any]] = Store(
            hass, STORAGE_VERSION, timeline_store_key(entry_id)
        )
        self.samples: deque[Sample] = deque(maxlen=TIMELINE_CAP)
        self.entities: dict[str, dict[str, Any]] = {}  # short id -> entity id, charger, role
        self.ids: dict[str, str] = {}  # entity id -> short id
        self.last: dict[str, str] = {}  # short id -> last state recorded
        self.flaps: dict[str, dict[str, Any]] = {}
        self.attr_only: Counter[str] = Counter()
        self.split_tests: list[dict[str, Any]] = []
        # Starting limits of a split test while it runs. Still set after a restart means the
        # test was cut off (crash or power loss) and the limits may not have been restored.
        self.split_running: dict[str, Any] | None = None
        self.split_interrupted: dict[str, Any] | None = None
        self.listeners: list[Callable[[Sample], None]] = []
        # Other parts of the probe keep small data in this store: key -> function giving
        # the data to write. What was loaded is in self.loaded under the same key.
        self.providers: dict[str, Callable[[], Any]] = {}
        self.loaded: dict[str, Any] = {}
        self.dropped = 0
        self.saves = 0
        self.restore_info: dict[str, Any] = {}
        self._save_pending = False

    # ------------------------------------------------------------------ storage

    async def async_load(self) -> None:
        """Restore samples and counts from the store."""
        data = await self.store.async_load() or {}
        names: dict[str, str] = {}  # one string object per short id, to save memory
        for sample in data.get("samples", []):
            if isinstance(sample, list) and len(sample) == 3:
                sid = names.setdefault(str(sample[1]), str(sample[1]))
                self.samples.append([float(sample[0]), sid, str(sample[2])])
        self.entities = dict(data.get("entities", {}))
        self.ids = {info["entity_id"]: sid for sid, info in self.entities.items()}
        self.last = dict(data.get("last", {}))
        self.flaps = {
            sid: {**info, "events": deque(info.get("events", []), maxlen=FLAP_EVENTS_KEPT)}
            for sid, info in data.get("flaps", {}).items()
        }
        self.attr_only = Counter(data.get("attr_only", {}))
        self.split_tests = list(data.get("split_tests", []))[-SPLIT_TESTS_KEPT:]
        self.dropped = int(data.get("dropped", 0))
        self.split_interrupted = data.get("split_running")
        self.loaded = dict(data.get("extra", {}))
        self.restore_info = {
            "store_key": self.store.key,
            "found": bool(data),
            "samples": len(self.samples),
            "saved_at": data.get("saved_at"),
        }
        _LOGGER.info("Timeline restored: %s", self.restore_info)

    @callback
    def _data(self) -> dict[str, Any]:
        self._save_pending = False
        self.saves += 1
        return {
            "samples": list(self.samples),
            "entities": self.entities,
            "last": self.last,
            "flaps": {sid: {**f, "events": list(f["events"])} for sid, f in self.flaps.items()},
            "attr_only": dict(self.attr_only),
            "split_tests": self.split_tests,
            "split_running": self.split_running,
            "extra": {key: provide() for key, provide in self.providers.items()},
            "dropped": self.dropped,
            "saved_at": dt_util.utcnow().isoformat(),
        }

    @callback
    def schedule_save(self) -> None:
        """Write a few minutes after the first unsaved change, and at Home Assistant's stop.

        async_delay_save moves the write back on every call, so it is only called when no
        write is waiting; otherwise a steady stream of samples would never be written.
        """
        if not self._save_pending:
            self._save_pending = True
            self.store.async_delay_save(self._data, TIMELINE_SAVE_DELAY_S)

    async def async_save(self) -> None:
        """Write now."""
        await self.store.async_save(self._data())

    # ------------------------------------------------------------------ recording

    @callback
    def register(self, entity_id: str, charger: str | None, role: str) -> None:
        """Start recording an entity. Its short id is the entity id without the domain."""
        sid = self.ids.get(entity_id)
        if sid is None:
            sid = entity_id.split(".", 1)[1]
            if sid in self.entities and self.entities[sid]["entity_id"] != entity_id:
                sid = entity_id
            self.ids[entity_id] = sid
        self.entities[sid] = {"entity_id": entity_id, "charger": charger, "role": role}

    @callback
    def add(self, entity_id: str, state: str | None) -> None:
        """Record a state, unless it equals the last one (an attribute-only change)."""
        if (sid := self.ids.get(entity_id)) is None:
            return
        value = "removed" if state is None else state[:40]
        prev = self.last.get(sid)
        if value == prev:
            self.attr_only[sid] += 1
            return
        now = dt_util.utcnow().timestamp()
        self.last[sid] = value
        if value in UNUSABLE and prev is not None and prev not in UNUSABLE:
            flap = self.flaps.setdefault(
                sid, {"count": 0, "seconds": 0.0, "events": deque(maxlen=FLAP_EVENTS_KEPT)}
            )
            flap["count"] += 1
            flap["events"].append([round(now, 1), None, value])
        elif value not in UNUSABLE and prev in UNUSABLE and (flap := self.flaps.get(sid)):
            events = flap["events"]
            if events and events[-1][1] is None:
                back = round(now - events[-1][0], 1)
                events[-1][1] = back
                flap["seconds"] = round(flap["seconds"] + back, 1)
        self._append([round(now, 1), sid, value])

    @callback
    def marker(self, what: str) -> None:
        """Record the probe's own start or stop, so restart gaps are visible.

        After a start the last states are forgotten: each entity's first state is recorded
        again, and entities coming back from a restart are not counted as flapping.
        """
        if what == "start":
            self.last.clear()
        self._append([round(dt_util.utcnow().timestamp(), 1), MARKER, what])

    @callback
    def _append(self, sample: Sample) -> None:
        if len(self.samples) == self.samples.maxlen:
            self.dropped += 1
        self.samples.append(sample)
        for listener in self.listeners:
            listener(sample)
        self.schedule_save()

    @callback
    def add_split_test(self, record: dict[str, Any]) -> None:
        """Keep a finished split test with the timeline."""
        self.split_tests = [*self.split_tests, record][-SPLIT_TESTS_KEPT:]
        self.schedule_save()

    # ------------------------------------------------------------------ summaries

    def flapping(self) -> dict[str, Any]:
        """Unavailable and unknown counts per entity, and how they cluster in bursts."""
        per_entity = {
            sid: {
                "entity_id": self.entities.get(sid, {}).get("entity_id"),
                "count": f["count"],
                "seconds_unusable": f["seconds"],
                "events": [
                    [dt_util.utc_from_timestamp(t).isoformat(timespec="seconds"), back, s]
                    for t, back, s in f["events"]
                ],
            }
            for sid, f in self.flaps.items()
        }
        # Changes into unavailable of Easee entities, merged into bursts of BURST_WINDOW_S.
        times = sorted(
            (t, sid)
            for sid, f in self.flaps.items()
            if self.entities.get(sid, {}).get("charger")
            for t, _back, _s in f["events"]
        )
        bursts: list[dict[str, Any]] = []
        for t, sid in times:
            if bursts and t - bursts[-1]["t"] <= BURST_WINDOW_S:
                bursts[-1]["entities"].add(sid)
            else:
                bursts.append({"t": t, "entities": {sid}})
        gaps = [b["t"] - a["t"] for a, b in pairwise(bursts)]
        return {
            "per_entity": per_entity,
            "total": sum(f["count"] for f in self.flaps.values()),
            "bursts": len(bursts),
            "entities_per_burst_avg": (
                round(sum(len(b["entities"]) for b in bursts) / len(bursts), 1) if bursts else None
            ),
            "seconds_between_bursts": (
                {
                    "min": round(min(gaps), 1),
                    "avg": round(sum(gaps) / len(gaps), 1),
                    "max": round(max(gaps), 1),
                }
                if gaps
                else None
            ),
            "last_bursts": [
                [
                    dt_util.utc_from_timestamp(b["t"]).isoformat(timespec="seconds"),
                    sorted(b["entities"]),
                ]
                for b in bursts[-20:]
            ],
            "attribute_only_changes": dict(self.attr_only),
        }

    def as_diagnostics(self) -> dict[str, Any]:
        """Everything recorded, for the diagnostics download."""
        oldest = self.samples[0][0] if self.samples else None
        newest = self.samples[-1][0] if self.samples else None
        return {
            "store_key": self.store.key,
            "cap": self.samples.maxlen,
            "count": len(self.samples),
            "dropped_by_cap": self.dropped,
            "oldest": dt_util.utc_from_timestamp(oldest).isoformat() if oldest else None,
            "newest": dt_util.utc_from_timestamp(newest).isoformat() if newest else None,
            "hours_covered": round((newest - oldest) / 3600, 2) if oldest and newest else 0,
            "restore": self.restore_info,
            "writes_this_run": self.saves,
            "sample_format": "[unix time s, short id (entity id without domain), state]",
            "entities": self.entities,
            "unavailable": self.flapping(),
            "samples": list(self.samples),
        }
