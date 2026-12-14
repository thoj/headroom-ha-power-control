"""Limit changes by others: every change of a charger's dynamic limit the probe did not make.

Built from the timeline sample by sample and sends nothing. Every change of the reported
dynamic limit is kept, with the status, reason for no current and smart charging switch at
that moment, and how long since the charger was plugged in. The plug-in summary covers only
the first minutes after a plug-in; this one covers the whole day, to show who else sets the
limit and when: after every resume, at set times, or at random.

Who made a change is decided when the summary is shown, from what the probe records about its
own sends:
- "probe": within PROBE_CALL_TAIL_S after a call the probe sent to that charger (a limit
  call, pause, resume, 0 A or the resume order test's limit);
- "during probe test": while one of the probe's tests ran on that charger, but not right after
  one of its calls (Easee or another service reacting to the test, as the 20 A seen 50 s after
  a resume);
- "other": anything else.
"""

from __future__ import annotations

from collections import deque
from collections.abc import Iterable
from typing import Any

from homeassistant.core import callback
from homeassistant.util import dt as dt_util

from .const import FOREIGN_KEPT, PROBE_CALL_TAIL_S
from .plugin import BEFORE_SEND_S, parse_time
from .timeline import MARKER, UNUSABLE, Sample, Timeline

USED_ROLES = frozenset({"status", "reason_no_current", "dynamic_limit", "smart_charging"})
DISCONNECTED = "disconnected"
LIMIT_TOLERANCE_A = 0.05
PROBE = "probe"
DURING_TEST = "during probe test"
OTHER = "other"


def _num(value: Any) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _local(t: float, fmt: str) -> str:
    return dt_util.as_local(dt_util.utc_from_timestamp(t)).strftime(fmt)


def _a(value: float | None) -> str:
    return "?" if value is None else f"{value:g}"


class ForeignLimits:
    """Fed every timeline sample. Unavailable and unknown keep the last known value."""

    def __init__(self, timeline: Timeline) -> None:
        """Start empty. Feed it the restored samples, then every new one."""
        self.timeline = timeline
        self.values: dict[str, str] = {}
        self.plugged_at: dict[str, float] = {}
        self.changes: dict[str, deque[dict[str, Any]]] = {}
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

    @callback
    def feed(self, sample: Sample) -> None:
        """Apply one timeline sample."""
        t, sid, state = sample
        if sid == MARKER:
            if state == "start":
                # Values first seen after a restart are no change seen as it happened.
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
        if role == "status":
            if prev == DISCONNECTED and state != DISCONNECTED:
                self.plugged_at[label] = t
            elif state == DISCONNECTED:
                self.plugged_at.pop(label, None)
            return
        if role != "dynamic_limit" or prev is None:
            return
        old, new = _num(prev), _num(state)
        if new is None or (old is not None and abs(new - old) < LIMIT_TOLERANCE_A):
            return
        plugged = self.plugged_at.get(label)
        self.changes.setdefault(label, deque(maxlen=FOREIGN_KEPT)).append(
            {
                "t": t,
                "from_a": old,
                "to_a": new,
                "status": self._value(label, "status"),
                "reason_no_current": self._value(label, "reason_no_current"),
                "smart_charging": self._value(label, "smart_charging"),
                "since_plug_in_s": None if plugged is None else round(t - plugged),
            }
        )

    # ------------------------------------------------------------------ summaries

    @staticmethod
    def classify(
        change: dict[str, Any],
        label: str,
        calls: Iterable[dict[str, Any]],
        tests: Iterable[dict[str, Any]],
    ) -> dict[str, Any]:
        """One change in readable form, marked probe, during probe test or other."""
        t = change["t"]
        before = [c for c in calls if c["charger"] == label and c["t"] - BEFORE_SEND_S <= t]
        last = before[-1] if before else None  # calls are sorted by time, ties in order
        since_call = None if last is None else round(t - last["t"], 1)
        if since_call is not None and since_call <= PROBE_CALL_TAIL_S:
            by = PROBE
        elif any(w["charger"] == label and w["from"] <= t <= w["to"] for w in tests):
            by = DURING_TEST
        else:
            by = OTHER
        return {
            "at": dt_util.as_local(dt_util.utc_from_timestamp(t)).isoformat(timespec="seconds"),
            **{k: v for k, v in change.items() if k != "t"},
            "by": by,
            "since_probe_call_s": since_call,
            "last_probe_call": None if last is None else last["what"],
        }

    def views(
        self, label: str, calls: list[dict[str, Any]], tests: list[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        """All kept changes of one charger, oldest first."""
        return [self.classify(c, label, calls, tests) for c in self.changes.get(label, [])]

    def labels(self) -> list[str]:
        """Chargers with a limit change seen."""
        return sorted(self.changes)

    def details(self, calls: list[dict[str, Any]], tests: list[dict[str, Any]]) -> dict[str, Any]:
        """Per charger every kept change, and the probe's own calls they were checked against."""
        return {
            "per_charger": {label: self.views(label, calls, tests) for label in self.labels()},
            "counts": {
                label: {
                    by: sum(1 for v in self.views(label, calls, tests) if v["by"] == by)
                    for by in (PROBE, DURING_TEST, OTHER)
                }
                for label in self.labels()
            },
            "probe_calls_known": len(calls),
            "method": (
                "every change of the reported dynamic limit, with the status, reason for no "
                "current and smart charging switch known at that moment (unavailable keeps the "
                f"last value); 'probe' when it came within {PROBE_CALL_TAIL_S:.0f} s after a "
                "call the probe sent to that charger, 'during probe test' when a probe test ran "
                "on that charger but no call of it came just before, else 'other'. Calls are "
                "known from the kept test records and the last 30 limit calls since the last "
                f"restart; the last {FOREIGN_KEPT} changes per charger are kept"
            ),
        }

    def answer(self, calls: list[dict[str, Any]], tests: list[dict[str, Any]]) -> str:
        """Short answer: per charger how many changes were not the probe's, and the last ones."""
        parts = []
        for label in self.labels():
            views = self.views(label, calls, tests)
            foreign = [v for v in views if v["by"] != PROBE]
            if not foreign:
                parts.append(f"{label}: none by others ({len(views)} by the probe)")
                continue
            text = f"{label}: {len(foreign)} not by the probe"
            for v in foreign[-3:]:
                t = parse_time(v["at"]) or 0.0
                text += f"; {_local(t, '%H:%M:%S')} {_a(v['from_a'])}>{_a(v['to_a'])} A"
                if v["by"] == DURING_TEST:
                    text += f" (during test, {v['since_probe_call_s']} s after a probe call)"
                elif v["since_plug_in_s"] is not None and v["since_plug_in_s"] < 600:
                    text += f" ({v['since_plug_in_s']} s after plug-in)"
                else:
                    text += f" ({v['status']})"
            parts.append(text)
        return " | ".join(parts) or "No dynamic limit change seen yet"


def _walk_sent_at(item: Any, found: list[tuple[Any, str]], name: str = "") -> None:
    """Collect every sent_at in a test record, with the name of the call it belongs to."""
    if isinstance(item, dict):
        if "sent_at" in item:
            found.append((item["sent_at"], str(item.get("name") or name or "call")))
        for key, value in item.items():
            _walk_sent_at(value, found, key if isinstance(value, dict) else name)
    elif isinstance(item, list):
        for value in item:
            _walk_sent_at(value, found, name)


def probe_calls(probe: Any) -> list[dict[str, Any]]:
    """Every call the probe is known to have sent to a charger, from what it records.

    The number, Test all targets, Restore initial limit and the split test are in probe.calls
    (the last 30 since the last restart). The pause, phase, 0 A and resume order tests keep
    their calls with sent_at in their records; earlier records that were cut to summaries have
    none, and count only as test windows.
    """
    out: list[dict[str, Any]] = []
    for call in list(getattr(probe, "calls", [])):
        if (t := parse_time(call.get("at"))) is not None and call.get("charger"):
            out.append({"charger": str(call["charger"]), "t": t, "what": "limit call"})
    tests = (
        (probe.pause, probe.pause.tests, "pause/resume test"),
        (probe.phase, probe.phase.tests, "phase switch test"),
        (probe.zero, probe.zero.tests, "0 A limit test"),
        (probe.resume, probe.resume.tests, "resume order test"),
    )
    for test, finished, source in tests:
        running = getattr(test, "record", None)
        for rec in [*finished, *([running] if running else [])]:
            labels = rec.get("chargers") or [rec.get("charger")]
            found: list[tuple[Any, str]] = []
            _walk_sent_at(rec, found)
            for sent_at, name in found:
                if (t := parse_time(sent_at)) is None:
                    continue
                for label in labels:
                    if label:
                        out.append({"charger": str(label), "t": t, "what": f"{source}: {name}"})
    out.sort(key=lambda c: c["t"])
    return out
