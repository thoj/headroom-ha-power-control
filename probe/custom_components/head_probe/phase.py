"""Manual phase switch test: what both chargers on the circuit do when it drops to one phase.

Runs only when its button is pressed. It records both chargers on the circuit for 30 s,
sends easee.set_circuit_dynamic_limit with phase 1 at the circuit rating and phases 2 and 3
at 0 A (time to live 5 minutes, so it expires by itself), records 3 minutes, then sends all
three phases at the rating with no time to live and records 2 more minutes.

If a call fails, or the test is aborted (second press, unload, Home Assistant stop), the
restore is sent at once. After a restart nothing is sent: the 5 minute time to live ends the
phase cut by itself.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from collections import Counter, deque
from typing import TYPE_CHECKING, Any

from homeassistant.components import persistent_notification
from homeassistant.core import HomeAssistant, State, callback
from homeassistant.util import dt as dt_util

from .circuit import is_charging
from .const import (
    DOMAIN,
    PHASE_BASELINE_S,
    PHASE_CALL_TIMEOUT_S,
    PHASE_CHARGING_W,
    PHASE_MIN_CURRENT_A,
    PHASE_POLL_S,
    PHASE_RESTORE_TTL_MIN,
    PHASE_RESTORE_WATCH_S,
    PHASE_STOPPED_W,
    PHASE_SWITCH_TTL_MIN,
    PHASE_SWITCH_WATCH_S,
    PHASE_VOLTS,
    POWER_UNITS,
)
from .easee import (
    CIRCUIT_MAX_A,
    CIRCUIT_MIN_P1_A,
    EASEE_DOMAIN,
    SERVICE_CIRCUIT_DYNAMIC_LIMIT,
    async_call_easee,
)
from .timeline import UNUSABLE

if TYPE_CHECKING:
    from .probe import Charger, Probe

_LOGGER = logging.getLogger(__name__)

TESTS_KEPT = 5
# Easee statuses (easee_hass const.py EASEE_STATUS) that mean a car is plugged in.
CONNECTED = frozenset(
    {
        "awaiting_start",
        "charging",
        "completed",
        "ready_to_charge",
        "awaiting_authorization",
        "de_authorizing",
    }
)
# Roles the test reads. A missing one is listed with the disabled entity that would fit.
READ_ROLES = (
    "status",
    "power",
    "current",
    "dynamic_limit",
    "output_limit",
    "reason_no_current",
    "phase_mode",
    "circuit_limit",
)
COLUMNS = (
    "t_s",
    "window",
    "status",
    "power_w",
    "current_a",
    "dynamic_limit_a",
    "output_limit_a",
    "reason_no_current",
    "phases_est",
    "output_phase",
    "phases_output",
    "in_currents_a",
    "circuit_limit_a",
)
CIRCUIT_KEYS = ("dynamicCircuitCurrentP1", "dynamicCircuitCurrentP2", "dynamicCircuitCurrentP3")


def _num(value: Any) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def is_connected(status: str | None) -> bool:
    """True for an Easee status that means a car is plugged in."""
    return status is not None and status.lower() in CONNECTED


def estimate_phases(power_w: float | None, current_a: float | None) -> int | None:
    """Phases in use from power / (current x 230 V), rounded to 1 or 3. None if unknown."""
    if power_w is None or current_a is None:
        return None
    if current_a < PHASE_MIN_CURRENT_A or power_w <= PHASE_STOPPED_W:
        return None
    return 1 if power_w / (current_a * PHASE_VOLTS) < 2 else 3


def phases_from_output_phase(value: Any) -> int | None:
    """Phases from Easee's outputPhase (10-15 one phase, 20-22 two, 30 three, 0 unassigned),
    as a number or as an enum name like P3_T2_T3_T4_T5_TN."""
    number = _num(value)
    if number is not None:
        return int(number // 10) if number >= 10 else None
    if isinstance(value, str) and (match := re.match(r"\s*P(\d)", value, re.IGNORECASE)):
        return int(match.group(1))
    return None


def _attr(state: State | None, suffix: str) -> Any:
    """Return the attribute whose name ends with suffix (case ignored), e.g. outputphase."""
    if state is None:
        return None
    for name, value in state.attributes.items():
        if name.lower().endswith(suffix):
            return value
    return None


def _power_w(state: State | None) -> float | None:
    if state is None or state.state in UNUSABLE:
        return None
    value = _num(state.state)
    factor = POWER_UNITS.get(state.attributes.get("unit_of_measurement", ""), None)
    if value is None or factor is None:
        return None
    return round(value * factor)


def easee_cached_circuit_limits(hass: HomeAssistant) -> dict[str, Any]:
    """Read only: the circuit dynamic limit easee_hass holds per circuit.

    easee_hass skips set_circuit_dynamic_limit without an error when all three phases equal
    these values and time_to_live is 0 (controller.check_circuit_current), so this shows
    whether the restore can have been skipped.
    """
    try:
        controller = hass.data.get(EASEE_DOMAIN, {}).get("controller")
        if controller is None:
            return {"error": "no easee controller in hass.data"}
        out: dict[str, Any] = {}
        for data in getattr(controller, "chargers_data", []):
            circuit_id = str(data.circuit.id)
            if circuit_id in out:
                continue  # easee_hass compares with the first charger of the circuit
            values = []
            for key in CIRCUIT_KEYS:
                try:
                    values.append(data.state[key])
                except Exception:  # other integration's internals
                    values.append(None)
            out[circuit_id] = values
    except Exception as err:  # read only: never let this break the test
        return {"error": f"{type(err).__name__}: {err}"}
    return out


class _RefusedError(Exception):
    """The phase switch test cannot start."""


class PhaseSwitchTest:
    """Circuit to one phase for 3 minutes, back to three phases, record both chargers."""

    def __init__(self, probe: Probe) -> None:
        """Idle until the button is pressed. Results are kept in the timeline's store."""
        self.probe = probe
        self.task: asyncio.Task[None] | None = None
        self.chargers: list[Charger] = []
        self.record: dict[str, Any] | None = None
        self.refusals: deque[dict[str, Any]] = deque(maxlen=10)
        self.abort_reason: str | None = None
        self._abort = asyncio.Event()
        self._window = "baseline"
        self._t0 = 0.0
        self._last_row: dict[str, list[Any]] = {}
        self.tests: list[dict[str, Any]] = []
        self.interrupted: dict[str, Any] | None = None
        self.running_info: dict[str, Any] | None = None
        probe.timeline.providers["phase_tests"] = lambda: self.tests
        probe.timeline.providers["phase_running"] = lambda: self.running_info

    @property
    def running(self) -> bool:
        """True while a test is running."""
        return self.task is not None and not self.task.done()

    def _notify(self, message: str) -> None:
        persistent_notification.async_create(
            self.probe.hass,
            message,
            title="Headroom probe: phase switch test",
            notification_id=f"{DOMAIN}_phase",
        )

    @callback
    def restore(self) -> None:
        """After the timeline's store is loaded: take the finished tests, and say so if a
        test was cut off. Nothing is sent by itself."""
        self.tests = list(self.probe.timeline.loaded.get("phase_tests", []))[-TESTS_KEPT:]
        self.interrupted = self.probe.timeline.loaded.get("phase_running")
        if not (cut := self.interrupted):
            return
        _LOGGER.error(
            "A phase switch test on circuit %s started %s was cut off before the restore was "
            "confirmed. Nothing is sent now: the one-phase limit had a time to live of %s "
            "minutes, after which the circuit falls back by itself. Check it in the Easee app",
            cut.get("circuit_id"),
            cut.get("started"),
            PHASE_SWITCH_TTL_MIN,
        )
        self._notify(
            f"A phase switch test started {cut.get('started')} was cut off before the restore "
            f"was confirmed. Nothing was sent after the restart. The one-phase limit expires "
            f"{PHASE_SWITCH_TTL_MIN} minutes after it was sent, and the circuit then falls back "
            "to its offline limit. Check the circuit in the Easee app."
        )

    # ------------------------------------------------------------------ control

    async def async_press(self) -> None:
        """Start a test, or abort the running one (which restores at once)."""
        if self.running:
            self.abort("button pressed again")
            return
        try:
            plan = self._check_start()
        except _RefusedError as err:
            self.refusals.append(
                {"at": dt_util.now().isoformat(timespec="seconds"), "why": str(err)}
            )
            _LOGGER.warning("Phase switch test refused: %s", err)
            self._notify(f"Refused: {err}")
            return
        self.chargers = plan["chargers"]
        self.abort_reason = None
        self._abort = asyncio.Event()
        self.task = self.probe.hass.async_create_background_task(
            self._run(plan), f"{DOMAIN} phase switch test"
        )

    @callback
    def abort(self, reason: str) -> None:
        """Stop at once. The runner then sends the restore, if a phase cut was sent."""
        if self.running and not self._abort.is_set():
            self.abort_reason = reason
            self._abort.set()
            _LOGGER.warning("Phase switch test aborting: %s", reason)

    async def async_stop(self, reason: str) -> None:
        """Abort and wait until the restore was sent (unload, Home Assistant stop)."""
        if self.task is None or self.task.done():
            return
        self.abort(reason)
        _done, pending = await asyncio.wait({self.task}, timeout=60)
        if pending:
            _LOGGER.error("Phase switch test did not finish within 60 s")

    def circuit_chargers(self) -> tuple[list[Charger], Any, str]:
        """The watched chargers on the same circuit as the first one, the circuit id, and
        how they were picked."""
        chargers = list(self.probe.chargers.values())
        if not chargers:
            return [], None, "no charger watched"
        ids = self.probe.circuit_ids()
        first = chargers[0]
        circuit_id = ids.get(first.label)
        if circuit_id is None:
            return chargers, None, "circuit id not in the status attributes: all watched chargers"
        same = [c for c in chargers if str(ids.get(c.label)) == str(circuit_id)]
        return same, circuit_id, "same circuit_id in the status attributes"

    def _check_start(self) -> dict[str, Any]:
        probe = self.probe
        hass = probe.hass
        if probe.split.running:
            raise _RefusedError("the circuit split test is running")
        if probe.pause.running:
            raise _RefusedError("the pause/resume test is running")
        if probe.zero.running:
            raise _RefusedError("the 0 A limit test is running")
        if probe.resume.running:
            raise _RefusedError("the resume order test is running")
        if not hass.services.has_service(EASEE_DOMAIN, SERVICE_CIRCUIT_DYNAMIC_LIMIT):
            raise _RefusedError("easee.set_circuit_dynamic_limit is not available")
        chargers, circuit_id, how = self.circuit_chargers()
        if not chargers:
            raise _RefusedError("no Easee charger is watched")
        rating, source = probe.circuit_rating()
        rating_a = round(rating)
        if not CIRCUIT_MIN_P1_A <= rating_a <= CIRCUIT_MAX_A:
            raise _RefusedError(f"circuit rating {rating} A ({source}) is not 6 to 40 A")
        statuses: dict[str, str | None] = {}
        for c in chargers:
            state = c.state(hass, "status")
            statuses[c.label] = state.state if state else None
        if not any(is_connected(s) for s in statuses.values()):
            raise _RefusedError(f"no charger on the circuit has a car connected ({statuses})")
        return {
            "chargers": chargers,
            "circuit_id": circuit_id,
            "chargers_picked_by": how,
            "rating_a": rating_a,
            "rating_source": source,
            "addressed_by": "device_id",
            "addressed_charger": chargers[0],
            "statuses": statuses,
        }

    # ------------------------------------------------------------------ recording

    def _rel(self) -> float:
        return round(time.monotonic() - self._t0, 1)

    def _row(self, charger: Charger, window: str) -> list[Any]:
        hass = self.probe.hass
        status = charger.state(hass, "status")
        power_w = _power_w(charger.state(hass, "power"))
        current_state = charger.state(hass, "current")
        current = charger.number(hass, "current")
        output_phase = _attr(status, "outputphase")
        in_currents = None
        if current_state is not None:
            values = [
                (name, _num(value))
                for name, value in current_state.attributes.items()
                if "incurrent" in name.lower()
            ]
            in_currents = [round(v, 1) if v is not None else None for _n, v in sorted(values)]
        circuit = charger.state(hass, "circuit_limit")
        circuit_limit = (
            [_num(_attr(circuit, key.lower())) for key in CIRCUIT_KEYS] if circuit else None
        )
        reason = charger.state(hass, "reason_no_current")
        return [
            self._rel(),
            window,
            status.state if status else None,
            power_w,
            current,
            charger.number(hass, "dynamic_limit"),
            charger.number(hass, "output_limit"),
            reason.state if reason else None,
            estimate_phases(power_w, current),
            output_phase,
            phases_from_output_phase(output_phase),
            in_currents or None,
            circuit_limit,
        ]

    def _sample(self, rec: dict[str, Any]) -> None:
        """Add a row per charger whose values changed since its last row."""
        for charger in self.chargers:
            row = self._row(charger, self._window)
            last = self._last_row.get(charger.label)
            if last is None or last[1:] != row[1:]:
                rec["timeline"].setdefault(charger.label, []).append(row)
                self._last_row[charger.label] = row
        rec["polls"] += 1

    async def _wait(self, seconds: float) -> bool:
        """Sleep, or return True at once when the test is aborted."""
        try:
            async with asyncio.timeout(seconds):
                await self._abort.wait()
        except TimeoutError:
            return False
        return True

    async def _watch(self, rec: dict[str, Any], window: str, seconds: float) -> bool:
        """Sample every PHASE_POLL_S for seconds. Return True if aborted."""
        self._window = window
        end = time.monotonic() + seconds
        self._sample(rec)
        while (remaining := end - time.monotonic()) > 0:
            aborted = await self._wait(min(PHASE_POLL_S, remaining))
            self._sample(rec)
            if aborted:
                return True
        return False

    async def _call(self, rec: dict[str, Any], name: str, data: dict[str, Any]) -> bool:
        """Send one set_circuit_dynamic_limit. Record it; return False on any error."""
        call: dict[str, Any] = {
            "name": name,
            "service": f"{EASEE_DOMAIN}.{SERVICE_CIRCUIT_DYNAMIC_LIMIT}",
            "data": dict(data),
            "sent_at": dt_util.now().isoformat(timespec="seconds"),
            "sent_at_s": self._rel(),
        }
        rec["calls"].append(call)
        t0 = time.perf_counter()
        try:
            async with asyncio.timeout(PHASE_CALL_TIMEOUT_S):
                await async_call_easee(self.probe.hass, SERVICE_CIRCUIT_DYNAMIC_LIMIT, dict(data))
        except Exception as err:  # any failure: the caller restores at once
            call["ok"] = False
            call["error"] = f"{type(err).__name__}: {err}"
            rec["errors"].append(f"{name}: {call['error']}")
            _LOGGER.error("Phase switch test: %s call failed: %s", name, err)
            return False
        call["ok"] = True
        call["call_ms"] = round((time.perf_counter() - t0) * 1000, 1)
        _LOGGER.info("Phase switch test: %s sent %s", name, data)
        return True

    async def _restore(self, rec: dict[str, Any], data: dict[str, Any]) -> bool:
        """Send all three phases at the rating with no time to live. One retry."""
        self._window = "restored"
        rating = data["current_p1"]
        cache = easee_cached_circuit_limits(self.probe.hass)
        values = cache.get(str(rec["circuit_id"])) if rec["circuit_id"] is not None else None
        if values is None and len(cache) == 1 and "error" not in cache:
            values = next(iter(cache.values()))
        rec["easee_cache_before_restore"] = cache
        rec["restore_may_be_skipped_by_easee_hass"] = values is not None and all(
            _num(v) == rating for v in values
        )
        if rec["windows"].get("restored_at_s") is None:
            rec["windows"]["restored_at_s"] = self._rel()
        for attempt in (1, 2):
            if await self._call(rec, f"restore (attempt {attempt})", data):
                return True
            if attempt == 1:
                await asyncio.sleep(5)
        return False

    async def _run(self, plan: dict[str, Any]) -> None:
        hass = self.probe.hass
        rating = plan["rating_a"]
        addressed: Charger = plan["addressed_charger"]
        target = {"device_id": addressed.device_id}
        switch_data = {
            **target,
            "current_p1": rating,
            "current_p2": 0,
            "current_p3": 0,
            "time_to_live": PHASE_SWITCH_TTL_MIN,
        }
        restore_data = {
            **target,
            "current_p1": rating,
            "current_p2": rating,
            "current_p3": rating,
            "time_to_live": PHASE_RESTORE_TTL_MIN,
        }
        chargers: list[Charger] = plan["chargers"]
        rec: dict[str, Any] = {
            "started": dt_util.now().isoformat(timespec="seconds"),
            "circuit_id": plan["circuit_id"],
            "chargers": [c.label for c in chargers],
            "chargers_picked_by": plan["chargers_picked_by"],
            "rating_a": rating,
            "rating_source": plan["rating_source"],
            "action": {
                "service": f"{EASEE_DOMAIN}.{SERVICE_CIRCUIT_DYNAMIC_LIMIT}",
                "addressed_by": plan["addressed_by"],
                "addressed_charger": addressed.label,
                "fields_listed_by_easee": self.probe.circuit_limit_fields,
                "switch": switch_data,
                "restore": restore_data,
                "time_to_live_unit": "minutes (easee_hass services.yaml)",
            },
            "watch_s": {
                "baseline": PHASE_BASELINE_S,
                "switched": PHASE_SWITCH_WATCH_S,
                "restored": PHASE_RESTORE_WATCH_S,
                "poll": PHASE_POLL_S,
            },
            "before": {
                c.label: {
                    "status": plan["statuses"].get(c.label),
                    "phase_mode": (s.state if (s := c.state(hass, "phase_mode")) else None),
                    "status_attributes": (
                        dict(s.attributes) if (s := c.state(hass, "status")) else None
                    ),
                    "missing_or_disabled": {
                        role: next(
                            (
                                e["entity_id"]
                                for e in c.entities
                                if e["role_guess"] == role and e["disabled_by"]
                            ),
                            None,
                        )
                        for role in READ_ROLES
                        if role not in c.roles
                    },
                }
                for c in chargers
            },
            "windows": {"baseline_at_s": 0.0, "switched_at_s": None, "restored_at_s": None},
            "calls": [],
            "errors": [],
            "polls": 0,
            "timeline_columns": list(COLUMNS),
            "timeline": {},
            "result": None,
        }
        self.record = rec
        self._t0 = time.monotonic()
        self._last_row = {}
        self._window = "baseline"
        self._notify(
            f"Started on circuit {plan['circuit_id']} ({', '.join(rec['chargers'])}). "
            f"{PHASE_BASELINE_S:.0f} s baseline, then one phase for "
            f"{PHASE_SWITCH_WATCH_S / 60:.0f} min, then three phases again for "
            f"{PHASE_RESTORE_WATCH_S / 60:.0f} min. Press the button again to restore at once."
        )
        sent_cut = False
        restored = False
        try:
            try:
                if not await self._watch(rec, "baseline", PHASE_BASELINE_S):
                    rec["easee_cache_before_switch"] = easee_cached_circuit_limits(hass)
                    # Written before the call: after a restart this says the circuit may
                    # still be on one phase. Nothing is sent then; the time to live ends it.
                    self.running_info = {
                        "started": rec["started"],
                        "circuit_id": plan["circuit_id"],
                        "chargers": rec["chargers"],
                        "switch": switch_data,
                    }
                    await self.probe.timeline.async_save()
                    sent_cut = True  # a failed or timed-out call may still reach Easee
                    rec["windows"]["switched_at_s"] = self._rel()
                    self._window = "switched"
                    if await self._call(rec, "switch", switch_data):
                        await self._watch(rec, "switched", PHASE_SWITCH_WATCH_S)
                    else:
                        rec["result"] = f"switch call failed: {rec['errors'][-1]}"
            finally:
                if sent_cut:  # always, also on error or cancel
                    restored = await self._restore(rec, restore_data)
            if restored and not self._abort.is_set():
                await self._watch(rec, "restored", PHASE_RESTORE_WATCH_S)
            if rec["result"] is None:
                rec["result"] = f"aborted: {self.abort_reason}" if self._abort.is_set() else "done"
        except asyncio.CancelledError:
            rec["result"] = "cancelled (Home Assistant stopping)"
            raise
        except Exception as err:  # the restore was sent above whatever went wrong
            rec["result"] = f"error: {type(err).__name__}: {err}"
            rec["errors"].append(rec["result"])
            _LOGGER.exception("Phase switch test failed")
        finally:
            rec["ended"] = dt_util.now().isoformat(timespec="seconds")
            rec["windows"]["ended_at_s"] = self._rel()
            rec["restored"] = restored if sent_cut else "nothing was sent"
            try:
                rec["summary"] = self.summarise(rec)
            except Exception as err:  # keep the record and the report even if this fails
                rec["summary"] = {}
                rec["errors"].append(f"summary failed: {type(err).__name__}: {err}")
                _LOGGER.exception("Phase switch test: summary failed")
            self.record = None
            if restored or not sent_cut:
                self.running_info = None
            self.tests = [*self.tests, rec][-TESTS_KEPT:]
            self.probe.timeline.schedule_save()
            self._report(rec, sent_cut, restored)

    # ------------------------------------------------------------------ results

    @staticmethod
    def summarise(rec: dict[str, Any]) -> dict[str, Any]:
        """Per charger: phases before, during and after, stops, switch times, resumed."""
        windows = rec["windows"]
        t_switch = windows.get("switched_at_s")
        t_restore = windows.get("restored_at_s")
        t_end = windows.get("ended_at_s")
        cols = rec["timeline_columns"]
        out: dict[str, Any] = {}
        for label, raw in rec["timeline"].items():
            rows = [dict(zip(cols, r, strict=True)) for r in raw]
            out[label] = _summarise_charger(rows, t_switch, t_restore, t_end)
        return out

    def _report(self, rec: dict[str, Any], sent_cut: bool, restored: bool) -> None:
        lines = [f"Result: {rec['result']}."]
        for label, s in rec["summary"].items():
            lines.append(f"- {label}: {_charger_line(s)}")
        if rec["errors"]:
            lines.append(f"Errors: {rec['errors']}")
        if sent_cut and not restored:
            lines.insert(
                0,
                "**The restore failed. The one-phase limit expires "
                f"{PHASE_SWITCH_TTL_MIN} minutes after it was sent and the circuit then falls "
                "back to its offline limit. Check the circuit in the Easee app.**",
            )
            _LOGGER.error("Phase switch test could not restore the circuit: %s", rec["calls"])
        elif rec.get("restore_may_be_skipped_by_easee_hass"):
            lines.insert(
                0,
                "**easee_hass already held the full limit, so it may have skipped the restore. "
                "Check the circuit in the Easee app.**",
            )
        _LOGGER.warning("Phase switch test finished: %s", rec)
        self._notify("\n".join(lines))

    def details(self) -> dict[str, Any]:
        """Running test, refusals, the last test in full and earlier summaries."""
        earlier = [
            {k: t.get(k) for k in ("started", "result", "restored", "summary")}
            for t in self.tests[:-1]
        ]
        return {
            "interrupted_before_last_start": self.interrupted,
            "set_circuit_dynamic_limit_fields": self.probe.circuit_limit_fields,
            "running": self.record,
            "refusals": list(self.refusals),
            "last": self.tests[-1] if self.tests else None,
            "earlier": earlier,
        }

    def answer(self) -> str:
        """Short answer from the last test."""
        if self.record is not None:
            return f"running on circuit {self.record['circuit_id']}, window {self._window}"
        last = self.tests[-1] if self.tests else None
        if self.refusals and (last is None or self.refusals[-1]["at"] >= last.get("ended", "")):
            return f"Refused: {self.refusals[-1]['why']}"
        if last is None:
            return "Not run yet: press Run phase switch test with a car connected"
        parts = [str(last["result"])[:40]]
        parts += [f"{label}: {_charger_line(s)}" for label, s in last["summary"].items()]
        return "; ".join(parts)


# ---------------------------------------------------------------------- summary helpers


def _drawing(row: dict[str, Any]) -> bool:
    """True while the charger draws current."""
    power = row["power_w"]
    if power is not None:
        return power > PHASE_STOPPED_W
    return is_charging(row["status"])


def _at(rows: list[dict[str, Any]], t: float | None) -> dict[str, Any] | None:
    """The row in force at time t (the last one at or before it)."""
    if t is None:
        return None
    found = None
    for row in rows:
        if row["t_s"] > t:
            break
        found = row
    return found


def _between(rows: list[dict[str, Any]], start: float | None, end: float | None) -> list[dict]:
    if start is None:
        return []
    return [r for r in rows if r["t_s"] >= start and (end is None or r["t_s"] < end)]


def _common(values: list[Any]) -> Any:
    values = [v for v in values if v is not None]
    return Counter(values).most_common(1)[0][0] if values else None


def _first(rows: list[dict[str, Any]], start: float, key: str, value: Any) -> float | None:
    hit = next((r for r in rows if r[key] == value), None)
    return round(hit["t_s"] - start, 1) if hit else None


def _first_change(rows: list[dict[str, Any]], before: dict | None, start: float, key: str):
    if before is None:
        return None
    hit = next((r for r in rows if r[key] != before[key]), None)
    return [round(hit["t_s"] - start, 1), hit[key]] if hit else None


def _phases(rows: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "estimate": _common([r["phases_est"] for r in rows]),
        "output_phase": _common([r["phases_output"] for r in rows]),
    }


def _second_half(rows: list[dict[str, Any]], start: float, end: float) -> list[dict[str, Any]]:
    """The row in force at the middle of [start, end) and every row after it in the window:
    the steady state once the chargers have had time to react."""
    mid = start + (end - start) / 2
    first = _at(rows, mid)
    return [*([first] if first else []), *_between(rows, mid, end)]


def _resumed(row: dict[str, Any]) -> bool:
    """True when the row shows the car charging again."""
    if row["power_w"] is not None:
        return row["power_w"] > PHASE_CHARGING_W
    return is_charging(row["status"])


def _stops(
    rows: list[dict[str, Any]], start_row: dict[str, Any], t_switch: float, end: float
) -> list[dict[str, Any]]:
    """Spells without current from the switch to the end, in seconds after the switch."""
    stops: list[dict[str, Any]] = []
    since: float | None = None
    for row in [start_row, *_between(rows, t_switch, None)]:
        t = max(row["t_s"], t_switch)
        if not _drawing(row) and since is None:
            since = t
        elif _drawing(row) and since is not None:
            stops.append({"from_s": round(since - t_switch, 1), "seconds": round(t - since, 1)})
            since = None
    if since is not None:
        stops.append(
            {
                "from_s": round(since - t_switch, 1),
                "seconds": round(end - since, 1),
                "still_stopped_at_end": True,
            }
        )
    return stops


def _summarise_charger(
    rows: list[dict[str, Any]], t_switch: float | None, t_restore: float | None, t_end: float | None
) -> dict[str, Any]:
    out: dict[str, Any] = {"phases_before": _phases(_between(rows, 0.0, t_switch) or rows[:1])}
    start_row = _at(rows, t_switch)
    out["status_before"] = start_row["status"] if start_row else None
    was_drawing = start_row is not None and _drawing(start_row)
    out["charging_before"] = was_drawing
    if t_switch is None or start_row is None:
        return out
    end = t_end if t_end is not None else rows[-1]["t_s"]
    switch_end = t_restore if t_restore is not None else end
    during = _between(rows, t_switch, switch_end)
    out["phases_during"] = _phases(_second_half(rows, t_switch, switch_end))
    out["to_one_phase_after_s"] = {
        "estimate": _first(during, t_switch, "phases_est", 1),
        "output_phase": _first(during, t_switch, "phases_output", 1),
    }
    out["after_switch_first_change_s"] = {
        key: _first_change(during, start_row, t_switch, key)
        for key in ("status", "current_a", "phases_est", "phases_output", "reason_no_current")
    }
    out["status_sequence_switched"] = [[round(r["t_s"] - t_switch, 1), r["status"]] for r in during]
    stops = _stops(rows, start_row, t_switch, end)
    out["stops_after_switch"] = stops
    if was_drawing:
        in_switch = [s for s in stops if s["from_s"] < switch_end - t_switch]
        out["kept_charging_through_switch"] = not in_switch
        out["stop_seconds_from_switch"] = round(sum(s["seconds"] for s in in_switch), 1)
        out["stop_seconds_from_restore"] = round(
            sum(s["seconds"] for s in stops if s not in in_switch), 1
        )
    if t_restore is None:
        return out
    after = _between(rows, t_restore, None)
    restore_row = _at(rows, t_restore) or start_row
    out["phases_after"] = _phases(_second_half(rows, t_restore, end) or [restore_row])
    out["to_three_phases_after_restore_s"] = {
        "estimate": _first(after, t_restore, "phases_est", 3),
        "output_phase": _first(after, t_restore, "phases_output", 3),
    }
    out["after_restore_first_change_s"] = {
        key: _first_change(after, restore_row, t_restore, key)
        for key in ("status", "current_a", "phases_est", "phases_output")
    }
    out["status_sequence_restored"] = [[round(r["t_s"] - t_restore, 1), r["status"]] for r in after]
    if was_drawing:
        out["resumed"] = _resumed(rows[-1])
        back = next((r for r in after if _resumed(r)), None)
        out["charging_after_restore_s"] = round(back["t_s"] - t_restore, 1) if back else None
    return out


def _charger_line(s: dict[str, Any]) -> str:
    """One short line per charger for the answer and the notification."""

    def ph(key: str) -> str:
        value = s.get(key) or {}
        return str(value.get("estimate") or value.get("output_phase") or "?")

    text = f"{ph('phases_before')}>{ph('phases_during')}>{ph('phases_after')} ph"
    if not s.get("charging_before"):
        return f"{text}, not charging before ({s.get('status_before')})"
    if s.get("kept_charging_through_switch"):
        text += ", kept charging"
    else:
        text += f", stopped {s.get('stop_seconds_from_switch', 0):.0f} s"
    one = (s.get("to_one_phase_after_s") or {}).get("estimate")
    three = (s.get("to_three_phases_after_restore_s") or {}).get("estimate")
    text += f", 1ph after {one} s, 3ph after {three} s"
    if "resumed" in s:
        text += ", resumed" if s["resumed"] else ", NOT resumed"
    return text
