"""Plug-in limits: what sets the charger dynamic limit right after plug-in, and to what.

Built from the timeline sample by sample, like the status and session summaries, and sends
nothing. A plug-in is a charger's status leaving "disconnected". For the first 5 minutes after
it, every change of the reported dynamic limit is kept, with the status and reason for no
current at that moment, and the first time the status says charging. The smart charging switch
is recorded too when the charger has one (switch.<charger>_smart_charging).

Whether the probe itself caused a change is decided when the summary is shown: a change counts
as "probe" when one of the probe's tests was running on that charger, or one of its limit calls
(the number, Test all targets, Restore initial limit, the split test) was sent to it, at that
time. Otherwise it is "other".
"""

from __future__ import annotations

from collections import deque
from collections.abc import Iterable
from datetime import UTC, datetime
from typing import Any

from homeassistant.core import callback
from homeassistant.util import dt as dt_util

from .circuit import is_charging
from .const import PLUGIN_WINDOW_S, PLUGINS_KEPT, PROBE_SEND_TAIL_S
from .timeline import MARKER, UNUSABLE, Sample, Timeline

DISCONNECTED = "disconnected"
USED_ROLES = frozenset({"status", "reason_no_current", "dynamic_limit", "smart_charging"})
BEFORE_SEND_S = 2.0  # test start times have whole seconds
LIMIT_TOLERANCE_A = 0.05
PROBE = "probe"
OTHER = "other"


def _num(value: Any) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _iso(t: float | None) -> str | None:
    if t is None:
        return None
    return dt_util.as_local(dt_util.utc_from_timestamp(t)).isoformat(timespec="seconds")


def _a(value: float | None) -> str:
    return "?" if value is None else f"{value:g}"


def parse_time(value: Any) -> float | None:
    """Unix time of an ISO time string as the probe writes them; naive means UTC."""
    if not value:
        return None
    try:
        moment = datetime.fromisoformat(str(value))
    except ValueError:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return moment.timestamp()


class PluginLimits:
    """Fed every timeline sample. Unavailable and unknown keep the last known value."""

    def __init__(self, timeline: Timeline) -> None:
        """Start empty. Feed it the restored samples, then every new one."""
        self.timeline = timeline
        self.values: dict[str, str] = {}
        self.open: dict[str, dict[str, Any]] = {}
        self.done: dict[str, deque[dict[str, Any]]] = {}
        self._by_sid: dict[str, tuple[str, str]] = {}
        self._sids: dict[str, dict[str, str]] = {}
        self._index_size = -1

    def replay(self, samples: list[Sample]) -> None:
        """Feed samples restored from the store."""
        for sample in samples:
            self.feed(sample)

    def _index(self) -> dict[str, tuple[str, str]]:
        if len(self.timeline.entities) != self._index_size:
            self._by_sid, self._sids = {}, {}
            for sid, info in self.timeline.entities.items():
                if info.get("charger") and info.get("role") in USED_ROLES:
                    self._by_sid[sid] = (info["charger"], info["role"])
                    self._sids.setdefault(info["charger"], {})[info["role"]] = sid
            self._index_size = len(self.timeline.entities)
        return self._by_sid

    def _value(self, label: str, role: str) -> str | None:
        sid = self._sids.get(label, {}).get(role)
        return self.values.get(sid) if sid else None

    def _close(self, label: str, why: str) -> None:
        if (rec := self.open.pop(label, None)) is not None:
            rec["closed"] = why
            self.done.setdefault(label, deque(maxlen=PLUGINS_KEPT)).append(rec)

    @callback
    def feed(self, sample: Sample) -> None:
        """Apply one timeline sample."""
        t, sid, state = sample
        for label in [k for k, rec in self.open.items() if t - rec["t"] > PLUGIN_WINDOW_S]:
            self._close(label, "window over")
        if sid == MARKER:
            if state == "start":
                # A status change right after a restart is no plug-in seen as it happened.
                for label in list(self.open):
                    self.open[label]["cut_by_restart"] = True
                    self._close(label, "probe restarted")
                self.values.clear()
            return
        if state in UNUSABLE:
            return
        info = self._index().get(sid)
        if info is None:
            return
        label, role = info
        prev = self.values.get(sid)
        self.values[sid] = state
        rec = self.open.get(label)
        if role == "status":
            if prev == DISCONNECTED and state != DISCONNECTED:
                self._close(label, "plugged in again")
                rec = self._start(t, label, state)
            elif rec is not None and state == DISCONNECTED:
                rec["unplugged_after_s"] = round(t - rec["t"], 1)
                self._close(label, "unplugged")
                return
            if rec is not None and rec["charging_after_s"] is None and is_charging(state):
                rec["charging_after_s"] = round(t - rec["t"], 1)
        elif role == "dynamic_limit" and rec is not None:
            old, new = _num(prev), _num(state)
            if new is None or (old is not None and abs(new - old) < LIMIT_TOLERANCE_A):
                return
            rec["changes"].append(
                {
                    "t": t,
                    "after_s": round(t - rec["t"], 1),
                    "from_a": old,
                    "to_a": new,
                    "status": self._value(label, "status"),
                    "reason_no_current": self._value(label, "reason_no_current"),
                }
            )

    def _start(self, t: float, label: str, status: str) -> dict[str, Any]:
        has_switch = "smart_charging" in self._sids.get(label, {})
        rec: dict[str, Any] = {
            "t": t,
            "status_at_plug_in": status,
            "reason_at_plug_in": self._value(label, "reason_no_current"),
            "limit_at_plug_in_a": _num(self._value(label, "dynamic_limit")),
            "smart_charging": (
                self._value(label, "smart_charging") if has_switch else "no switch recorded"
            ),
            "changes": [],
            "charging_after_s": None,
            "unplugged_after_s": None,
        }
        self.open[label] = rec
        return rec

    # ------------------------------------------------------------------ summaries

    def plug_ins(self, label: str) -> list[dict[str, Any]]:
        """The last plug-ins of a charger, oldest first, the open one last."""
        items = [*self.done.get(label, []), *([self.open[label]] if label in self.open else [])]
        return items[-PLUGINS_KEPT:]

    def labels(self) -> list[str]:
        """Chargers with a plug-in seen."""
        return sorted(set(self.done) | set(self.open))

    @staticmethod
    def view(
        rec: dict[str, Any], label: str, windows: Iterable[dict[str, Any]], *, is_open: bool
    ) -> dict[str, Any]:
        """One plug-in in readable form, each change marked probe or other."""
        mine = [w for w in windows if w["charger"] == label]
        changes = []
        for change in rec["changes"]:
            hits = [w["source"] for w in mine if w["from"] <= change["t"] <= w["to"]]
            changes.append(
                {k: v for k, v in change.items() if k != "t"}
                | {"by": PROBE if hits else OTHER, "probe_sends": sorted(set(hits))}
            )
        return {
            "plugged_in": _iso(rec["t"]),
            "status_at_plug_in": rec["status_at_plug_in"],
            "reason_at_plug_in": rec["reason_at_plug_in"],
            "limit_at_plug_in_a": rec["limit_at_plug_in_a"],
            "smart_charging_at_plug_in": rec["smart_charging"],
            "changes": changes,
            "charging_after_s": rec["charging_after_s"],
            "unplugged_after_s": rec["unplugged_after_s"],
            "window_open": is_open,
            "closed": rec.get("closed"),
        }

    def details(self, windows: list[dict[str, Any]]) -> dict[str, Any]:
        """Per charger the last plug-ins with their limit changes."""
        return {
            "per_charger": {
                label: [
                    self.view(r, label, windows, is_open=r is self.open.get(label))
                    for r in self.plug_ins(label)
                ]
                for label in self.labels()
            },
            "probe_sends": [
                {**w, "from": _iso(w["from"]), "to": _iso(w["to"])} for w in windows[-50:]
            ],
            "method": (
                "a plug-in is the status leaving disconnected; for "
                f"{PLUGIN_WINDOW_S / 60:.0f} minutes after it every change of the reported "
                "dynamic limit is kept, with the status and reason for no current known at "
                "that moment (unavailable keeps the last value); a change is 'probe' when a "
                "probe test ran on that charger (from its start to "
                f"{PROBE_SEND_TAIL_S:.0f} s after its end) or a probe limit call went to it "
                f"(up to {PROBE_SEND_TAIL_S:.0f} s before the change), else 'other'. Limit "
                "calls are known since the last restart only (the last 30), tests as far back "
                "as each test keeps them; a restart closes an open plug-in"
            ),
        }

    def answer(self, windows: list[dict[str, Any]]) -> str:
        """Short answer: the latest plug-in of each charger."""
        parts = []
        for label in self.labels():
            rec = self.plug_ins(label)[-1]
            v = self.view(rec, label, windows, is_open=rec is self.open.get(label))
            at = dt_util.as_local(dt_util.utc_from_timestamp(rec["t"])).strftime("%H:%M")
            text = f"{label} {at}: {_a(v['limit_at_plug_in_a'])}"
            for c in v["changes"]:
                text += f" > {_a(c['to_a'])} @{c['after_s']:.0f} s ({c['by']})"
            if not v["changes"]:
                text += ", no change"
            if v["charging_after_s"] is not None:
                text += f"; charging @{v['charging_after_s']:.0f} s"
            elif v["window_open"]:
                text += "; not charging yet"
            elif v["closed"] in (None, "window over"):
                text += f"; no charging within {PLUGIN_WINDOW_S / 60:.0f} min"
            else:
                text += f"; no charging ({v['closed']})"
            parts.append(text)
        return " | ".join(parts) or "No plug-in seen yet (status never left disconnected)"


def probe_send_windows(probe: Any) -> list[dict[str, Any]]:
    """When the probe was sending to which charger, from what it already records.

    Tests: from their start to PROBE_SEND_TAIL_S after their end (now, if still running).
    Limit calls (probe.calls: the number, Test all targets, Restore initial limit and the split
    test): from BEFORE_SEND_S before to PROBE_SEND_TAIL_S after the call.
    """
    now = dt_util.utcnow().timestamp()
    out: list[dict[str, Any]] = []

    def add(labels: Iterable[Any], started: Any, ended: Any, source: str) -> None:
        if (start := parse_time(started)) is None:
            return
        end = parse_time(ended) if ended else now
        end = now if end is None else end
        for label in labels:
            if label:
                out.append(
                    {
                        "charger": str(label),
                        "from": start - BEFORE_SEND_S,
                        "to": end + PROBE_SEND_TAIL_S,
                        "source": source,
                    }
                )

    def records(test: Any, finished: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
        running = getattr(test, "record", None)
        return [*finished, *([running] if running else [])]

    for call in list(getattr(probe, "calls", [])):
        add([call.get("charger")], call.get("at"), call.get("at"), "limit call")
    tests = (
        (probe.split, probe.timeline.split_tests, "split test"),
        (probe.pause, probe.pause.tests, "pause/resume test"),
        (probe.phase, probe.phase.tests, "phase switch test"),
        (probe.zero, probe.zero.tests, "0 A limit test"),
        (probe.resume, probe.resume.tests, "resume order test"),
    )
    for test, finished, source in tests:
        for rec in records(test, finished):
            labels = rec.get("chargers") or [rec.get("charger")]
            add(labels, rec.get("started"), rec.get("ended"), source)
    out.sort(key=lambda w: w["from"])
    return out
