"""Status vocabulary and session energy, built from the timeline sample by sample.

Status vocabulary: every distinct status value each charger reported, when it was first and
last seen and how long it lasted, plus the reasons for no current seen while not charging.
This is what is needed to map Easee statuses onto connected, charging, paused, done, error.

Session energy: a session starts when the status leaves "disconnected" (plug-in) and ends
when it returns to it. For each session it records the session energy at plug-in, when the
session energy first drops (resets) relative to plug-in and to the charging start, and
compares the session energy gained with the integral of charger power.
"""

from __future__ import annotations

from collections import deque
from typing import Any

from homeassistant.core import callback
from homeassistant.util import dt as dt_util

from .circuit import is_charging
from .const import MAX_GAP_S
from .timeline import MARKER, UNUSABLE, Sample, Timeline

DISCONNECTED = "disconnected"
DROP_KWH = 0.0005  # a fall larger than this is a drop (reset) of session energy
DROP_BEFORE_PLUG_IN_S = 300.0  # a drop this soon before plug-in belongs to the session
USED_ROLES = frozenset(
    {"status", "reason_no_current", "session_energy", "lifetime_energy", "power"}
)


def _num(value: Any) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _iso(t: float | None) -> str | None:
    if t is None:
        return None
    return dt_util.as_local(dt_util.utc_from_timestamp(t)).isoformat(timespec="seconds")


def _span(seconds: float) -> str:
    return f"{seconds / 3600:.1f} h" if seconds >= 3600 else f"{seconds / 60:.0f} min"


def _seen(table: dict[str, dict[str, Any]], value: str, t: float, *, new: bool) -> None:
    rec = table.setdefault(value, {"first": t, "last": t, "count": 0, "seconds": 0.0})
    rec["last"] = t
    if new:
        rec["count"] += 1


class ChargerSessions:
    """Fed every timeline sample. Unavailable and unknown keep the last known value."""

    def __init__(self, timeline: Timeline) -> None:
        """Start empty. Feed it the restored samples, then every new one."""
        self.timeline = timeline
        self.values: dict[str, str] = {}
        self.last_t: float | None = None
        self.status: dict[str, dict[str, dict[str, Any]]] = {}
        self.reasons: dict[str, dict[str, dict[str, Any]]] = {}
        self.open: dict[str, dict[str, Any]] = {}
        self.sessions: dict[str, deque[dict[str, Any]]] = {}
        self.drops: dict[str, deque[dict[str, Any]]] = {}
        self.charging_since: dict[str, float] = {}
        self.unplugged_at: dict[str, float] = {}
        self._index: dict[str, dict[str, str]] = {}
        self._by_sid: dict[str, tuple[str, str]] = {}
        self._index_size = -1

    def replay(self, samples: list[Sample]) -> None:
        """Feed samples restored from the store."""
        for sample in samples:
            self.feed(sample)

    def _chargers(self) -> dict[str, dict[str, str]]:
        if len(self.timeline.entities) != self._index_size:
            self._index, self._by_sid = {}, {}
            for sid, info in self.timeline.entities.items():
                if info.get("charger") and info.get("role") in USED_ROLES:
                    self._index.setdefault(info["charger"], {})[info["role"]] = sid
                    self._by_sid[sid] = (info["charger"], info["role"])
            self._index_size = len(self.timeline.entities)
        return self._index

    def _value(self, label: str, role: str) -> str | None:
        sid = self._chargers().get(label, {}).get(role)
        return self.values.get(sid) if sid else None

    @callback
    def feed(self, sample: Sample) -> None:
        """Count the time since the previous sample, then apply this one."""
        t, sid, state = sample
        if self.last_t is not None:
            dt = t - self.last_t
            if not (sid == MARKER and state == "start") and 0 < dt <= MAX_GAP_S:
                self._integrate(dt)
        self.last_t = t
        if sid == MARKER or state in UNUSABLE:
            return
        self._chargers()
        if (info := self._by_sid.get(sid)) is not None:
            self._apply(t, info[0], info[1], state)
        self.values[sid] = state

    def _integrate(self, dt: float) -> None:
        values = self.values
        for label, sids in self._chargers().items():
            status = values.get(sids.get("status", ""))
            if status is None:
                continue
            self.status.setdefault(label, {}).setdefault(
                status, {"first": self.last_t, "last": self.last_t, "count": 0, "seconds": 0.0}
            )["seconds"] += dt
            charging = is_charging(status)
            if not charging and (reason := values.get(sids.get("reason_no_current", ""))):
                self.reasons.setdefault(label, {}).setdefault(
                    reason,
                    {"first": self.last_t, "last": self.last_t, "count": 0, "seconds": 0.0},
                )["seconds"] += dt
            if (sess := self.open.get(label)) is not None:
                if (power := _num(values.get(sids.get("power", "")))) is not None:
                    sess["power_kwh"] += power * dt / 3600
                if charging:
                    sess["charging_s"] += dt

    def _apply(self, t: float, label: str, role: str, state: str) -> None:
        prev = self._value(label, role)
        if role == "status":
            self._on_status(t, label, prev, state)
        elif role == "reason_no_current":
            status = self._value(label, "status")
            if status is not None and not is_charging(status):
                _seen(self.reasons.setdefault(label, {}), state, t, new=state != prev)
        elif role == "session_energy" and (value := _num(state)) is not None:
            self._on_session_energy(t, label, _num(prev), value)
        elif (
            role == "lifetime_energy"
            and (value := _num(state)) is not None
            and (sess := self.open.get(label)) is not None
        ):
            sess["lifetime_last"] = value
            if sess["lifetime_base"] is None:
                sess["lifetime_base"] = value

    def _on_status(self, t: float, label: str, prev: str | None, state: str) -> None:
        _seen(self.status.setdefault(label, {}), state, t, new=state != prev)
        if state == prev:
            return
        sess = self.open.get(label)
        if state != DISCONNECTED and (prev == DISCONNECTED or (prev is None and sess is None)):
            sess = self._open(t, label, plugged=prev == DISCONNECTED)
        if is_charging(state):
            self.charging_since[label] = t
            if sess is not None and sess["charging_start_t"] is None:
                sess["charging_start_t"] = t
        else:
            self.charging_since.pop(label, None)
        if state == DISCONNECTED:
            self.unplugged_at[label] = t
            if sess is not None:
                sess["end_t"] = t
                self.sessions.setdefault(label, deque(maxlen=20)).append(self.view(sess))
                del self.open[label]

    def _open(self, t: float, label: str, *, plugged: bool) -> dict[str, Any]:
        energy = _num(self._value(label, "session_energy"))
        lifetime = _num(self._value(label, "lifetime_energy"))
        sess: dict[str, Any] = {
            "start_t": t,
            "seen_from": "plug-in" if plugged else "first status seen (plug-in not seen)",
            "energy_at_plug_in": energy if plugged else None,
            "charging_start_t": None,
            "first_drop": None,
            "base_t": t,
            "energy_base": energy,
            "energy_last": energy,
            "lifetime_base": lifetime,
            "lifetime_last": lifetime,
            "power_kwh": 0.0,
            "charging_s": 0.0,
            "end_t": None,
        }
        drops = self.drops.get(label)
        last_drop = drops[-1] if drops else None
        if plugged and last_drop and 0 <= t - last_drop["t"] <= DROP_BEFORE_PLUG_IN_S:
            sess["first_drop"] = {**last_drop, "after_plug_in_s": round(last_drop["t"] - t, 1)}
        self.open[label] = sess
        return sess

    def _on_session_energy(self, t: float, label: str, prev: float | None, value: float) -> None:
        sess = self.open.get(label)
        if prev is not None and value < prev - DROP_KWH:
            charging_t = sess["charging_start_t"] if sess else None
            drop = {
                "t": t,
                "at": _iso(t),
                "from_kwh": prev,
                "to_kwh": value,
                "status": self._value(label, "status"),
                "after_plug_in_s": (
                    round(t - sess["start_t"], 1)
                    if sess and sess["seen_from"] == "plug-in"
                    else None
                ),
                "after_charging_start_s": round(t - charging_t, 1) if charging_t else None,
                "after_unplug_s": (
                    round(t - self.unplugged_at[label], 1) if label in self.unplugged_at else None
                ),
            }
            self.drops.setdefault(label, deque(maxlen=50)).append(drop)
            if sess is not None and sess["first_drop"] is None:
                sess["first_drop"] = drop
                # Count energy and power from the reset on, so both cover the same span.
                sess.update(base_t=t, energy_base=value, power_kwh=0.0)
                sess["lifetime_base"] = sess["lifetime_last"]
        if sess is not None:
            sess["energy_last"] = value
            if sess["energy_base"] is None:
                sess["energy_base"] = value

    # ------------------------------------------------------------------ summaries

    @staticmethod
    def view(sess: dict[str, Any]) -> dict[str, Any]:
        """One session in readable form, with energy against integrated power."""
        drop = sess["first_drop"]
        charging_t = sess["charging_start_t"]
        delta = (
            round(sess["energy_last"] - sess["energy_base"], 3)
            if sess["energy_last"] is not None and sess["energy_base"] is not None
            else None
        )
        lifetime = (
            round(sess["lifetime_last"] - sess["lifetime_base"], 3)
            if sess["lifetime_last"] is not None and sess["lifetime_base"] is not None
            else None
        )
        power = round(sess["power_kwh"], 3)
        diff_pct = (
            round((delta - power) / power * 100, 1) if delta is not None and power > 0.05 else None
        )
        return {
            "start": _iso(sess["start_t"]),
            "seen_from": sess["seen_from"],
            "end": _iso(sess["end_t"]),
            "energy_at_plug_in_kwh": sess["energy_at_plug_in"],
            "charging_start_after_s": (
                round(charging_t - sess["start_t"], 1) if charging_t is not None else None
            ),
            "first_drop": (
                {k: v for k, v in drop.items() if k != "t"}
                | {
                    "before_charging_start_s": (
                        round(charging_t - drop["t"], 1) if charging_t is not None else None
                    )
                }
                if drop
                else None
            ),
            "counted_from": _iso(sess["base_t"]),
            "session_energy_gained_kwh": delta,
            "lifetime_energy_gained_kwh": lifetime,
            "integrated_power_kwh": power,
            "session_minus_power_kwh": round(delta - power, 3) if delta is not None else None,
            "session_minus_power_pct": diff_pct,
            "charging_min": round(sess["charging_s"] / 60, 1),
        }

    def status_details(self) -> dict[str, Any]:
        """Status values and reasons per charger, longest first."""

        def table(rows: dict[str, dict[str, Any]]) -> dict[str, Any]:
            ordered = sorted(rows.items(), key=lambda kv: -kv[1]["seconds"])
            return {
                value: {
                    "first_seen": _iso(r["first"]),
                    "last_seen": _iso(r["last"]),
                    "times_entered": r["count"],
                    "hours": round(r["seconds"] / 3600, 3),
                }
                for value, r in ordered
            }

        return {
            "statuses": {label: table(rows) for label, rows in self.status.items()},
            "reasons_while_not_charging": {
                label: table(rows) for label, rows in self.reasons.items()
            },
            "method": (
                "time in a status runs from one timeline sample to the next; unavailable "
                f"keeps the last value; gaps over {MAX_GAP_S:.0f} s and restarts are skipped"
            ),
        }

    def status_answer(self) -> str:
        """Short answer: statuses per charger with hours."""
        if not self.status:
            return "No status recorded yet"
        parts = []
        for label, rows in self.status.items():
            ordered = sorted(rows.items(), key=lambda kv: -kv[1]["seconds"])
            text = ", ".join(f"{v} {_span(r['seconds'])}" for v, r in ordered)
            reasons = self.reasons.get(label, {})
            if reasons:
                top = sorted(reasons.items(), key=lambda kv: -kv[1]["seconds"])[:3]
                text += " (not charging: " + ", ".join(v for v, _ in top) + ")"
            parts.append(f"{label}: {text}")
        return "; ".join(parts)

    def session_details(self) -> dict[str, Any]:
        """Closed and open sessions, and every session energy drop."""
        labels = sorted(set(self.sessions) | set(self.open) | set(self.drops))
        return {
            label: {
                "sessions": list(self.sessions.get(label, [])),
                "open_session": self.view(self.open[label]) if label in self.open else None,
                "drops": [
                    {k: v for k, v in d.items() if k != "t"} for d in self.drops.get(label, [])
                ],
            }
            for label in labels
        }

    def session_answer(self) -> str:
        """Short answer: the latest session of each charger."""
        parts = []
        for label in sorted(set(self.sessions) | set(self.open)):
            done = len(self.sessions.get(label, []))
            latest = self.view(self.open[label]) if label in self.open else self.sessions[label][-1]
            words = [f"{label}: {done} done{' + 1 open' if label in self.open else ''}"]
            if drop := latest["first_drop"]:
                rel = []
                if drop.get("after_plug_in_s") is not None:
                    rel.append(f"{drop['after_plug_in_s']:+.0f} s from plug-in")
                if drop.get("before_charging_start_s") is not None:
                    rel.append(f"{drop['before_charging_start_s']:.0f} s before charging")
                words.append(f"reset {', '.join(rel) or 'seen'}")
            else:
                words.append("no reset seen")
            if latest["session_energy_gained_kwh"] is not None:
                pct = latest["session_minus_power_pct"]
                words.append(
                    f"{latest['session_energy_gained_kwh']:.2f} vs power "
                    f"{latest['integrated_power_kwh']:.2f} kWh"
                    + (f" ({pct:+.1f} %)" if pct is not None else "")
                )
            parts.append(" ".join(words[:1]) + ", " + ", ".join(words[1:]))
        return "; ".join(parts) or "No session seen yet (status never left disconnected)"
