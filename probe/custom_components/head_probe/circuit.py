"""Two chargers on one circuit: summary built from the timeline, and the manual split test.

The summary is fed every timeline sample in order and keeps time-weighted totals: how long
two chargers charged at once, each charger's current against its reported limit while
they did, and the summed current against the circuit rating.

The split test runs only when its button is pressed. It holds three pairs of dynamic
limits for a few minutes each and always puts both starting limits back. A car that stops
for less than a minute and starts again does not end it.
"""

from __future__ import annotations

import asyncio
import logging
from collections import Counter, deque
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from homeassistant.components import persistent_notification
from homeassistant.const import STATE_UNAVAILABLE
from homeassistant.core import State, callback
from homeassistant.util import dt as dt_util

from .const import (
    DOMAIN,
    MAX_GAP_S,
    SPLIT_BOTH_A,
    SPLIT_HOLD_S,
    SPLIT_MIN_A,
    SPLIT_POLL_S,
    SPLIT_STOP_ABORT_S,
    SPLIT_UNUSABLE_ABORT_S,
)
from .timeline import MARKER, UNUSABLE, Sample, Timeline

if TYPE_CHECKING:
    from .probe import Charger, Probe

_LOGGER = logging.getLogger(__name__)

OVER_TOLERANCE_A = 0.5  # current this far above a limit or rating counts as over it
USED_ROLES = frozenset({"status", "current", "dynamic_limit", "power"})
CHARGING = "charging"


def _num(value: Any) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _avg(values: list[float]) -> float | None:
    return round(sum(values) / len(values), 2) if values else None


def _iso(t: float) -> str:
    return dt_util.as_local(dt_util.utc_from_timestamp(t)).isoformat(timespec="seconds")


def is_charging(state: str | None) -> bool:
    """Return True for the Easee status that means a car is drawing current."""
    return state is not None and state.lower() == CHARGING


class _Totals:
    """Time-weighted totals for one charger while two chargers charge at once."""

    def __init__(self) -> None:
        self.current_as = 0.0  # ampere-seconds
        self.current_s = 0.0
        self.current_max = 0.0
        self.limit_as = 0.0
        self.limit_s = 0.0
        self.over_limit_s = 0.0
        self.power_kws = 0.0
        self.power_s = 0.0

    def as_dict(self) -> dict[str, Any]:
        cur_s, lim_s = self.current_s, self.limit_s
        return {
            "current_avg_a": round(self.current_as / cur_s, 2) if cur_s else None,
            "current_max_a": round(self.current_max, 2) if cur_s else None,
            "reported_limit_avg_a": round(self.limit_as / lim_s, 2) if lim_s else None,
            "seconds_current_over_limit": round(self.over_limit_s),
            "power_avg_kw": round(self.power_kws / self.power_s, 3) if self.power_s else None,
            "seconds_with_current": round(self.current_s),
        }


class CircuitAnalysis:
    """Running summary of the timeline. Unavailable states keep the last known value."""

    def __init__(self, timeline: Timeline, rating: Callable[[], tuple[float, str]]) -> None:
        """Start empty. Feed it the restored samples, then every new one."""
        self.timeline = timeline
        self._rating = rating
        self.values: dict[str, str] = {}  # short id -> last usable state
        self.last_t: float | None = None
        self.first_t: float | None = None
        self.observed_s = 0.0
        self.skipped_gaps = 0
        self.charging_s: Counter[str] = Counter()
        self.overlap_s = 0.0
        self.episodes: deque[list[float]] = deque(maxlen=20)  # [start, seconds]
        self._was_overlap = False
        self.per: dict[str, _Totals] = {}
        self.sum_as = 0.0
        self.sum_s = 0.0
        self.sum_max = 0.0
        self.over_rating_s = 0.0
        self.rating_used: tuple[float, str] | None = None
        self._index: dict[str, dict[str, str]] = {}
        self._index_size = -1
        self._used: set[str] = set()
        self._snap: tuple[list[str], dict[str, tuple[float | None, ...]]] | None = None

    def replay(self, samples: list[Sample]) -> None:
        """Feed samples restored from the store."""
        for sample in samples:
            self.feed(sample)

    @callback
    def feed(self, sample: Sample) -> None:
        """Take one sample: count the time since the previous one, then apply it."""
        t, sid, state = sample
        if self.first_t is None:
            self.first_t = t
        if self.last_t is not None:
            dt = t - self.last_t
            if sid == MARKER and state == "start":
                self.skipped_gaps += 1  # Home Assistant or the probe was down
                self._was_overlap = False
            elif 0 < dt <= MAX_GAP_S:
                self._integrate(dt, self.last_t)
            elif dt > MAX_GAP_S:
                self.skipped_gaps += 1
                self._was_overlap = False
        self.last_t = t
        if sid != MARKER and state not in UNUSABLE:
            self.values[sid] = state
            if sid in self._used:
                self._snap = None

    def _chargers(self) -> dict[str, dict[str, str]]:
        """Charger -> role -> short id, rebuilt when an entity is registered."""
        if len(self.timeline.entities) != self._index_size:
            self._index = {}
            for sid, info in self.timeline.entities.items():
                if info.get("charger") and info.get("role") in USED_ROLES:
                    self._index.setdefault(info["charger"], {})[info["role"]] = sid
            self._used = {sid for roles in self._index.values() for sid in roles.values()}
            self._index_size = len(self.timeline.entities)
            self._snap = None
        return self._index

    def _snapshot(self) -> tuple[list[str], dict[str, tuple[float | None, ...]]]:
        """Chargers charging now, and their (current, limit, power). Cached until a
        charger sample arrives, so meter samples cost almost nothing."""
        chargers = self._chargers()
        if self._snap is None:
            values = self.values
            charging: list[str] = []
            nums: dict[str, tuple[float | None, ...]] = {}
            for label in sorted(chargers):
                sids = chargers[label]
                status = values.get(sids.get("status", ""))
                current = _num(values.get(sids.get("current", "")))
                on = is_charging(status) if status is not None else (current or 0.0) > 1.0
                if on:
                    charging.append(label)
                    nums[label] = (
                        current,
                        _num(values.get(sids.get("dynamic_limit", ""))),
                        _num(values.get(sids.get("power", ""))),
                    )
            self._snap = (charging, nums)
        return self._snap

    def _integrate(self, dt: float, t0: float) -> None:
        self.observed_s += dt
        charging, nums = self._snapshot()
        for label in charging:
            self.charging_s[label] += dt
        if len(charging) < 2:
            self._was_overlap = False
            return
        self.overlap_s += dt
        if not self._was_overlap:
            self.episodes.append([t0, 0.0])
            self._was_overlap = True
        self.episodes[-1][1] += dt
        total: float | None = 0.0
        for label in charging:
            tot = self.per.setdefault(label, _Totals())
            current, limit, power = nums[label]
            if current is None:
                total = None
            else:
                tot.current_as += current * dt
                tot.current_s += dt
                tot.current_max = max(tot.current_max, current)
                if total is not None:
                    total += current
            if limit is not None:
                tot.limit_as += limit * dt
                tot.limit_s += dt
                if current is not None and current > limit + OVER_TOLERANCE_A:
                    tot.over_limit_s += dt
            if power is not None:
                tot.power_kws += power * dt
                tot.power_s += dt
        if total is not None:
            self.rating_used = rating = self._rating()
            self.sum_as += total * dt
            self.sum_s += dt
            self.sum_max = max(self.sum_max, total)
            if total > rating[0] + OVER_TOLERANCE_A:
                self.over_rating_s += dt

    def as_dict(self) -> dict[str, Any]:
        """Totals for the circuit summary."""
        rating = self.rating_used or self._rating()
        return {
            "recorded_h": round(self.observed_s / 3600, 2),
            "recorded_since": _iso(self.first_t) if self.first_t else None,
            "charging_h": {k: round(v / 3600, 2) for k, v in self.charging_s.items()},
            "both_charging_min": round(self.overlap_s / 60, 1),
            "both_charging_episodes": [[_iso(t), round(s / 60, 1)] for t, s in self.episodes],
            "per_charger_while_both": {k: v.as_dict() for k, v in self.per.items()},
            "summed_current_while_both": {
                "avg_a": round(self.sum_as / self.sum_s, 2) if self.sum_s else None,
                "max_a": round(self.sum_max, 2) if self.sum_s else None,
                "seconds_over_rating": round(self.over_rating_s),
                "rating_a": rating[0],
                "rating_source": rating[1],
            },
            "gaps_not_counted": self.skipped_gaps,
            "method": (
                "time-weighted over the timeline; charging means status 'charging' (or "
                "current above 1 A without a status entity); unavailable and unknown keep "
                f"the last known value; gaps over {MAX_GAP_S:.0f} s and restarts are skipped"
            ),
        }

    def answer(self) -> str:
        """Short answer for the circuit sensor."""
        if not self.observed_s:
            return "Nothing recorded yet"
        parts = [f"both charged {self.overlap_s / 60:.0f} min of {self.observed_s / 3600:.1f} h"]
        if not self.overlap_s:
            alone = ", ".join(f"{k} {v / 3600:.1f} h" for k, v in self.charging_s.items())
            parts.append(f"charged: {alone or 'none'}")
        for label, tot in self.per.items():
            d = tot.as_dict()
            if d["current_avg_a"] is not None:
                lim = d["reported_limit_avg_a"]
                lim_text = f"{lim:.0f}" if lim is not None else "?"
                parts.append(f"{label} {d['current_avg_a']:.1f} A of limit {lim_text}")
        if self.sum_s:
            rating = (self.rating_used or self._rating())[0]
            parts.append(
                f"sum {self.sum_as / self.sum_s:.1f} avg, {self.sum_max:.1f} max "
                f"vs {rating:.0f} A ({self.over_rating_s:.0f} s over)"
            )
        return "; ".join(parts)


class _RefusedError(Exception):
    """The split test cannot start."""


class SplitTest:
    """Manual split test: three pairs of limits, then both starting limits back."""

    def __init__(self, probe: Probe) -> None:
        """Idle until the button is pressed."""
        self.probe = probe
        self.task: asyncio.Task[None] | None = None
        self.pair: tuple[Charger, Charger] | None = None
        self.record: dict[str, Any] | None = None
        self.refusals: deque[dict[str, Any]] = deque(maxlen=10)
        self.abort_reason: str | None = None
        self._abort = asyncio.Event()

    @property
    def running(self) -> bool:
        """True while a test is running."""
        return self.task is not None and not self.task.done()

    def _notify(self, message: str) -> None:
        persistent_notification.async_create(
            self.probe.hass,
            message,
            title="Headroom probe: circuit split test",
            notification_id=f"{DOMAIN}_split",
        )

    # ------------------------------------------------------------------ control

    async def async_press(self) -> None:
        """Start a test, or abort the running one."""
        if self.running:
            self.abort("button pressed again")
            return
        try:
            a, b, start = self._check_start()
        except _RefusedError as err:
            self.refusals.append(
                {"at": dt_util.now().isoformat(timespec="seconds"), "why": str(err)}
            )
            _LOGGER.warning("Circuit split test refused: %s", err)
            self._notify(f"Refused: {err}")
            return
        self.pair = (a, b)
        self.abort_reason = None
        self._abort = asyncio.Event()
        self.task = self.probe.hass.async_create_background_task(
            self._run(a, b, start), f"{DOMAIN} circuit split test"
        )

    @callback
    def abort(self, reason: str) -> None:
        """Stop the running test at once. The runner then restores both limits."""
        if self.running and not self._abort.is_set():
            self.abort_reason = reason
            self._abort.set()
            _LOGGER.warning("Circuit split test aborting: %s", reason)

    @callback
    def on_status(self, charger: Charger, new: State | None) -> None:
        """A car that stops is not an abort at once: cars stop for a few seconds and start
        again by themselves. The hold loop aborts after SPLIT_STOP_ABORT_S without charging."""
        if not self.running or self.pair is None or charger not in self.pair:
            return
        if new is not None and new.state not in UNUSABLE and not is_charging(new.state):
            _LOGGER.info("Circuit split test: %s stopped (status %s)", charger.label, new.state)

    async def async_stop(self, reason: str) -> None:
        """Abort and wait until both limits are restored (unload, Home Assistant stop)."""
        if self.task is None or self.task.done():
            return
        self.abort(reason)
        _done, pending = await asyncio.wait({self.task}, timeout=60)
        if pending:
            _LOGGER.error("Circuit split test did not finish restoring within 60 s")

    # ------------------------------------------------------------------ steps

    def _check_start(self) -> tuple[Charger, Charger, dict[str, float]]:
        hass = self.probe.hass
        if self.probe.pause.running:
            raise _RefusedError("the pause/resume test is running")
        if self.probe.phase.running:
            raise _RefusedError("the phase switch test is running")
        if self.probe.zero.running:
            raise _RefusedError("the 0 A limit test is running")
        if self.probe.resume.running:
            raise _RefusedError("the resume order test is running")
        pair = self.probe.split_pair()
        if len(pair) < 2:
            raise _RefusedError("two chargers are needed; add the second one as a charger subentry")
        a, b = pair
        states: dict[str, str] = {}
        for c in pair:
            if not c.roles.get("status"):
                raise _RefusedError(f"{c.label} has no enabled status entity")
            state = c.state(hass, "status")
            states[c.label] = state.state if state else STATE_UNAVAILABLE
        if not all(is_charging(s) for s in states.values()):
            text = ", ".join(f"{k}: {v}" for k, v in states.items())
            raise _RefusedError(f"both chargers must report charging ({text})")
        start: dict[str, float] = {}
        for c in pair:
            limit = c.number(hass, "dynamic_limit")
            if limit is None:
                raise _RefusedError(f"{c.label} reports no dynamic charger limit")
            if limit < SPLIT_MIN_A:
                raise _RefusedError(f"{c.label} limit {limit} A is below {SPLIT_MIN_A} A")
            start[c.label] = limit
        return a, b, start

    @staticmethod
    def steps(
        a: Charger, b: Charger, la: float, lb: float
    ) -> list[tuple[str, list[tuple[Charger, float]]]]:
        """Return the limit pairs. Never below 6 A, never above a starting limit."""

        def clamp(value: float, top: float) -> float:
            return max(SPLIT_MIN_A, min(value, top))

        return [
            (f"{a.label} 6 A, {b.label} high", [(a, clamp(SPLIT_MIN_A, la)), (b, lb)]),
            (f"{a.label} high, {b.label} 6 A", [(a, la), (b, clamp(SPLIT_MIN_A, lb))]),
            (
                f"both {SPLIT_BOTH_A:.0f} A",
                [(a, clamp(SPLIT_BOTH_A, la)), (b, clamp(SPLIT_BOTH_A, lb))],
            ),
        ]

    async def _send(self, targets: list[tuple[Charger, float]]) -> None:
        """Send each limit, lowering ones first so the sum never rises on the way."""
        hass = self.probe.hass
        now = {c.key: c.number(hass, "dynamic_limit") for c, _ in targets}

        def change(item: tuple[Charger, float]) -> float:
            before = now[item[0].key]
            return item[1] - (before if before is not None else item[1])

        for charger, value in sorted(targets, key=change):
            await self.probe.async_set_limit(
                value, [self.probe.split_style()], charger=charger, use_ttl=False
            )

    async def _wait(self, seconds: float) -> bool:
        """Sleep, or return True at once when the test is aborted."""
        try:
            async with asyncio.timeout(seconds):
                await self._abort.wait()
        except TimeoutError:
            return False
        return True

    def _still_charging(
        self,
        pair: tuple[Charger, Charger],
        unusable: Counter[str],
        stopped: Counter[str] | None = None,
        stops: list[dict[str, Any]] | None = None,
        at_s: float = 0.0,
    ) -> str | None:
        """An abort reason, or None. A stop shorter than SPLIT_STOP_ABORT_S is recorded in
        stops and the step goes on."""
        stopped = Counter() if stopped is None else stopped
        for c in pair:
            state = c.state(self.probe.hass, "status")
            value = state.state if state else STATE_UNAVAILABLE
            if value in UNUSABLE:
                unusable[c.label] += 1
                if unusable[c.label] * SPLIT_POLL_S >= SPLIT_UNUSABLE_ABORT_S:
                    return f"{c.label} status {value} for {unusable[c.label] * SPLIT_POLL_S:.0f} s"
                continue
            unusable[c.label] = 0
            if is_charging(value):
                if stopped[c.label] and stops is not None:
                    stops.append(
                        {
                            "charger": c.label,
                            "at_s": round(at_s - stopped[c.label] * SPLIT_POLL_S),
                            "lasted_s": round(stopped[c.label] * SPLIT_POLL_S),
                        }
                    )
                stopped[c.label] = 0
                continue
            stopped[c.label] += 1
            if stopped[c.label] * SPLIT_POLL_S >= SPLIT_STOP_ABORT_S:
                return (
                    f"{c.label} stopped charging for {stopped[c.label] * SPLIT_POLL_S:.0f} s "
                    f"(status {value})"
                )
        return None

    async def _hold(self, step: dict[str, Any], pair: tuple[Charger, Charger]) -> None:
        hass = self.probe.hass
        polls = {c.label: {"current": [], "power": [], "limit": [], "output": []} for c in pair}
        sums: list[float] = []
        unusable: Counter[str] = Counter()
        stopped: Counter[str] = Counter()
        stops: list[dict[str, Any]] = []
        step["stops"] = stops  # Short stops by a car; the step goes on.
        done = 0
        for _ in range(max(1, round(SPLIT_HOLD_S / SPLIT_POLL_S))):
            if await self._wait(SPLIT_POLL_S):
                break
            at_s = (done + 1) * SPLIT_POLL_S
            if reason := self._still_charging(pair, unusable, stopped, stops, at_s):
                self.abort(reason)
                break
            done += 1
            currents = []
            for c in pair:
                p = polls[c.label]
                for role, key in (
                    ("current", "current"),
                    ("power", "power"),
                    ("dynamic_limit", "limit"),
                    ("output_limit", "output"),
                ):
                    if (value := c.number(hass, role)) is not None:
                        p[key].append(value)
                currents.append(c.number(hass, "current"))
            if all(x is not None for x in currents):
                sums.append(sum(x for x in currents if x is not None))
        step["held_s"] = round(done * SPLIT_POLL_S)
        step["chargers"] = {
            label: {
                "current_avg_a": _avg(p["current"]),
                "current_second_half_avg_a": _avg(p["current"][len(p["current"]) // 2 :]),
                "power_avg_kw": _avg(p["power"]),
                "reported_limit_avg_a": _avg(p["limit"]),
                "reported_limit_last_a": p["limit"][-1] if p["limit"] else None,
                "output_limit_last_a": p["output"][-1] if p["output"] else None,
                "polls": len(p["current"]),
            }
            for label, p in polls.items()
        }
        step["sum_current_avg_a"] = _avg(sums)
        step["sum_current_max_a"] = round(max(sums), 2) if sums else None

    async def _run(self, a: Charger, b: Charger, start: dict[str, float]) -> None:
        la, lb = start[a.label], start[b.label]
        rec: dict[str, Any] = {
            "started": dt_util.now().isoformat(timespec="seconds"),
            "chargers": [a.label, b.label],
            "start_limits": dict(start),
            "hold_s": SPLIT_HOLD_S,
            "poll_s": SPLIT_POLL_S,
            "steps": [],
            "result": None,
            "restore": {},
        }
        self.record = rec
        self.probe.timeline.split_running = {"started": rec["started"], "start_limits": start}
        await self.probe.timeline.async_save()
        _LOGGER.warning(
            "Circuit split test started: %s %s A, %s %s A. Restored at the end",
            a.label,
            la,
            b.label,
            lb,
        )
        self._notify(
            f"Started. Starting limits {a.label} {la} A, {b.label} {lb} A. Three steps of "
            f"{SPLIT_HOLD_S / 60:.0f} min. Press the button again to abort."
        )
        try:
            for name, targets in self.steps(a, b, la, lb):
                step: dict[str, Any] = {
                    "name": name,
                    "set": {c.label: v for c, v in targets},
                    "started": dt_util.now().isoformat(timespec="seconds"),
                }
                rec["steps"].append(step)
                _LOGGER.info("Circuit split test step %s: %s", name, step["set"])
                await self._send(targets)
                await self._hold(step, (a, b))
                if self._abort.is_set():
                    break
            rec["result"] = f"aborted: {self.abort_reason}" if self._abort.is_set() else "done"
        except asyncio.CancelledError:
            rec["result"] = "cancelled (Home Assistant stopping)"
            raise
        except Exception as err:  # restore below whatever went wrong
            rec["result"] = f"error: {type(err).__name__}: {err}"
            _LOGGER.exception("Circuit split test failed")
        finally:
            await self._restore(rec, ((a, la), (b, lb)))
            rec["ended"] = dt_util.now().isoformat(timespec="seconds")
            self.record = None
            self.probe.timeline.split_running = None
            self.probe.timeline.add_split_test(rec)
            self._report(rec)

    async def _restore(
        self, rec: dict[str, Any], targets: tuple[tuple[Charger, float], ...]
    ) -> None:
        for charger, value in targets:
            for attempt in (1, 2):
                try:
                    await self.probe.async_set_limit(
                        value, [self.probe.split_style()], charger=charger, use_ttl=False
                    )
                except Exception as err:  # try the other charger anyway
                    rec["restore"][charger.label] = f"failed: {type(err).__name__}: {err}"
                    _LOGGER.error(
                        "Restoring %s to %s A failed (attempt %s): %s",
                        charger.label,
                        value,
                        attempt,
                        err,
                    )
                    if attempt == 1:
                        await asyncio.sleep(5)
                else:
                    rec["restore"][charger.label] = f"ok {value} A"
                    break

    def _report(self, rec: dict[str, Any]) -> None:
        lines = [f"Result: {rec['result']}. Restore: {rec['restore']}.", ""]
        for step in rec["steps"]:
            per = step.get("chargers", {})
            text = ", ".join(
                f"{label} {v['current_avg_a']} A / {v['power_avg_kw']} kW "
                f"(limit {v['reported_limit_last_a']})"
                for label, v in per.items()
            )
            lines.append(f"- {step['name']} ({step.get('held_s', 0)} s): {text}")
        failed = [k for k, v in rec["restore"].items() if not str(v).startswith("ok")]
        if failed:
            lines.insert(0, f"**Restore failed for {', '.join(failed)}: set the limit by hand.**")
            _LOGGER.error("Circuit split test could not restore %s: %s", failed, rec["restore"])
        else:
            _LOGGER.warning("Circuit split test finished: %s", rec)
        self._notify("\n".join(lines))

    @callback
    def warn_if_interrupted(self) -> None:
        """At start: say so if a split test was cut off. Nothing is sent by itself."""
        if not (cut := self.probe.timeline.split_interrupted):
            return
        limits = ", ".join(f"{k} {v} A" for k, v in cut.get("start_limits", {}).items())
        _LOGGER.error(
            "A circuit split test started %s was cut off. Check the dynamic limits by hand: "
            "they were %s before the test",
            cut.get("started"),
            limits,
        )
        self._notify(
            f"A split test started {cut.get('started')} was cut off before it could restore "
            f"the limits. Check them in the Easee app. Before the test: {limits}."
        )

    def details(self) -> dict[str, Any]:
        """Running test, refusals and finished tests, for the circuit summary."""
        return {
            "interrupted_before_last_start": self.probe.timeline.split_interrupted,
            "running": self.record,
            "refusals": list(self.refusals),
            "finished": self.probe.timeline.split_tests,
        }

    def short(self) -> str | None:
        """One line about the running or the last split test."""
        if self.record is not None:
            return f"split test running, step {len(self.record['steps'])} of 3"
        if not self.probe.timeline.split_tests:
            return None
        last = self.probe.timeline.split_tests[-1]
        parts = []
        for step in last["steps"]:
            currents = [v["current_avg_a"] for v in step.get("chargers", {}).values()]
            parts.append("+".join(f"{c:.1f}" if c is not None else "?" for c in currents))
        return f"split test {last['result'][:30]}: {' / '.join(parts)} A"
