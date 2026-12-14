"""Manual 0 A limit test: what an Easee charger does when its dynamic limit is set to 0 A.

Runs only when its button is pressed, on the first watched charger (the one picked in
setup), and only while it charges. It reads and records the charger's dynamic limit, records
30 s, sends easee.set_charger_dynamic_limit with current 0 (no time to live), records 2
minutes, sends the recorded limit back (no time to live) and records 3 more minutes.

The recorded limit is sent back whenever the 0 A call was attempted: also when that call
fails or times out, and at once when the test is aborted (second press, unload, Home
Assistant stop), with one retry. After a restart nothing is sent: a marker written just
before the 0 A call makes the next start warn that the charger may still be at 0 A.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections import deque
from typing import TYPE_CHECKING, Any

from homeassistant.components import persistent_notification
from homeassistant.core import HomeAssistant, State, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.util import dt as dt_util

from .circuit import is_charging
from .const import (
    DOMAIN,
    POWER_BACK_KW,
    POWER_UNITS,
    POWER_ZERO_KW,
    ZERO_BASELINE_S,
    ZERO_CALL_TIMEOUT_S,
    ZERO_POLL_S,
    ZERO_RESTORE_WATCH_S,
    ZERO_WATCH_S,
)
from .easee import CHARGER_MIN_A, EASEE_DOMAIN, SERVICE_DYNAMIC_LIMIT, async_call_easee, build_call
from .timeline import UNUSABLE

if TYPE_CHECKING:
    from .probe import Charger, Probe

_LOGGER = logging.getLogger(__name__)

TESTS_KEPT = 5
# Roles the test reads. A missing one is listed with the disabled entity that would fit.
READ_ROLES = (
    "status",
    "power",
    "current",
    "dynamic_limit",
    "output_limit",
    "reason_no_current",
    "session_energy",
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
    "smart_charging",
    "session_energy_kwh",
)
POWER_ZERO_W = POWER_ZERO_KW * 1000  # power at or below this counts as stopped
POWER_BACK_W = POWER_BACK_KW * 1000  # power above this counts as charging
LIMIT_TOLERANCE_A = 0.05
RETRY_PAUSE_S = 5.0  # between the two restore tries
SETTLE_S = 5.0  # after an aborted test: wait this long at most for the limit to show


def _num(value: Any) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _power_w(state: State | None) -> float | None:
    if state is None or state.state in UNUSABLE:
        return None
    value = _num(state.state)
    factor = POWER_UNITS.get(state.attributes.get("unit_of_measurement", ""), None)
    if value is None or factor is None:
        return None
    return round(value * factor)


def _whole(value: float) -> int | float:
    """A whole number as int (easee_hass takes a positive int), anything else unchanged."""
    return int(value) if float(value).is_integer() else value


def smart_charging_entity(charger: Charger) -> str | None:
    """The charger's enabled smart charging switch (easee_hass key smart_charging), if any."""
    for info in charger.entities:
        entity_id = str(info.get("entity_id", ""))
        if not entity_id.startswith("switch.") or info.get("disabled_by"):
            continue
        if info.get("translation_key") == "smart_charging" or entity_id.endswith("_smart_charging"):
            return entity_id
    return None


def easee_cached_charger_limit(hass: HomeAssistant, serial: str | None) -> Any:
    """Read only: the dynamicChargerCurrent easee_hass holds for the charger.

    easee_hass does not send set_charger_dynamic_limit when the value asked for equals this
    and time_to_live is 0 (controller.check_charger_current returns False); the action then
    fails with an AttributeError instead. So this shows why a restore can fail.
    """
    try:
        controller = hass.data.get(EASEE_DOMAIN, {}).get("controller")
        if controller is None:
            return {"error": "no easee controller in hass.data"}
        for data in getattr(controller, "chargers_data", []):
            if str(data.product.id) == str(serial):
                try:
                    return data.state["dynamicChargerCurrent"]
                except Exception:  # other integration's internals
                    return {"error": "no dynamicChargerCurrent in its state"}
        return {"error": f"charger {serial} not in the easee controller"}
    except Exception as err:  # read only: never let this break the test
        return {"error": f"{type(err).__name__}: {err}"}


class _RefusedError(Exception):
    """The 0 A limit test cannot start."""


class ZeroLimitTest:
    """Charger dynamic limit to 0 A for 2 minutes, back to the recorded limit, record."""

    def __init__(self, probe: Probe) -> None:
        """Idle until the button is pressed. Results are kept in the timeline's store."""
        self.probe = probe
        self.task: asyncio.Task[None] | None = None
        self.charger: Charger | None = None
        self.record: dict[str, Any] | None = None
        self.refusals: deque[dict[str, Any]] = deque(maxlen=10)
        self.abort_reason: str | None = None
        self._abort = asyncio.Event()
        self._window = "baseline"
        self._t0 = 0.0
        self._last_row: list[Any] | None = None
        self._smart_entity: str | None = None
        self.tests: list[dict[str, Any]] = []
        self.interrupted: dict[str, Any] | None = None
        self.running_info: dict[str, Any] | None = None
        probe.timeline.providers["zero_limit_tests"] = lambda: self.tests
        probe.timeline.providers["zero_limit_running"] = lambda: self.running_info

    @property
    def running(self) -> bool:
        """True while a test is running."""
        return self.task is not None and not self.task.done()

    def _notify(self, message: str) -> None:
        persistent_notification.async_create(
            self.probe.hass,
            message,
            title="Headroom probe: 0 A limit test",
            notification_id=f"{DOMAIN}_zero_limit",
        )

    @callback
    def restore(self) -> None:
        """After the timeline's store is loaded: take the finished tests, and say so if a
        test was cut off. Nothing is sent by itself."""
        self.tests = list(self.probe.timeline.loaded.get("zero_limit_tests", []))[-TESTS_KEPT:]
        self.interrupted = self.probe.timeline.loaded.get("zero_limit_running")
        if not (cut := self.interrupted):
            return
        _LOGGER.error(
            "A 0 A limit test on %s started %s was cut off after 0 A was sent and before the "
            "limit was put back. Nothing is sent now. The 0 A limit was sent with no time to "
            "live, so it does not end by itself: the charger may stay at 0 A. Set its dynamic "
            "limit back to %s A by hand",
            cut.get("charger"),
            cut.get("started"),
            cut.get("limit_before_a"),
        )
        self._notify(
            f"**A 0 A limit test on {cut.get('charger')} started {cut.get('started')} was cut "
            "off after 0 A was sent and before the limit was put back.** Nothing was sent "
            "after the restart. The 0 A limit was sent with no time to live, so it does not "
            "end by itself: the charger may still be at 0 A and not charge. Check the charger "
            f"in the Easee app now and set its dynamic limit back to {cut.get('limit_before_a')} "
            "A by hand (the probe's Charger dynamic limit number does that for the charger "
            "picked in setup)."
        )

    # ------------------------------------------------------------------ control

    async def async_press(self) -> None:
        """Start a test, or abort the running one (which restores the limit at once)."""
        if self.running:
            self.abort("button pressed again")
            return
        try:
            plan = self._check_start()
        except _RefusedError as err:
            self.refusals.append(
                {"at": dt_util.now().isoformat(timespec="seconds"), "why": str(err)}
            )
            _LOGGER.warning("0 A limit test refused: %s", err)
            self._notify(f"Refused: {err}")
            return
        self.charger = plan["charger"]
        self.abort_reason = None
        self._abort = asyncio.Event()
        self.task = self.probe.hass.async_create_background_task(
            self._run(plan), f"{DOMAIN} 0 A limit test"
        )

    @callback
    def abort(self, reason: str) -> None:
        """Stop at once. The runner then sends the recorded limit, if 0 A was sent."""
        if self.running and not self._abort.is_set():
            self.abort_reason = reason
            self._abort.set()
            _LOGGER.warning("0 A limit test aborting: %s", reason)

    async def async_stop(self, reason: str) -> None:
        """Abort and wait until the limit was put back (unload, Home Assistant stop)."""
        if self.task is None or self.task.done():
            return
        self.abort(reason)
        _done, pending = await asyncio.wait({self.task}, timeout=60)
        if pending:
            _LOGGER.error("0 A limit test did not finish within 60 s")

    def _ready(self, charger: Charger) -> tuple[float, dict[str, Any]]:
        """Return (dynamic limit to put back, what was read). Raise _RefusedError unless the
        charger charges and its dynamic limit can be read and is 6 A or more."""
        hass = self.probe.hass
        status = charger.state(hass, "status")
        status_value = status.state if status else None
        power_w = _power_w(charger.state(hass, "power"))
        seen = {"status": status_value, "power_w": power_w}
        if not is_charging(status_value) or power_w is None or power_w <= POWER_BACK_W:
            raise _RefusedError(
                f"{charger.label} is not charging (status {status_value}, power {power_w} W; "
                f"needs status charging and more than {POWER_BACK_W:.0f} W)"
            )
        if "dynamic_limit" not in charger.roles:
            raise _RefusedError(
                f"{charger.label} has no enabled dynamic charger limit entity, so the limit to "
                "put back cannot be read"
            )
        limit_state = charger.state(hass, "dynamic_limit")
        limit = charger.number(hass, "dynamic_limit")
        seen["dynamic_limit"] = limit_state.state if limit_state else None
        if limit is None:
            raise _RefusedError(
                f"{charger.label} dynamic charger limit cannot be read "
                f"({seen['dynamic_limit']}), so there is no known value to put back"
            )
        if limit < CHARGER_MIN_A:
            raise _RefusedError(
                f"{charger.label} dynamic charger limit is {limit} A, below {CHARGER_MIN_A} A; "
                "set it to the usual value first"
            )
        return limit, seen

    def _check_start(self) -> dict[str, Any]:
        probe = self.probe
        hass = probe.hass
        if probe.split.running:
            raise _RefusedError("the circuit split test is running")
        if probe.pause.running:
            raise _RefusedError("the pause/resume test is running")
        if probe.phase.running:
            raise _RefusedError("the phase switch test is running")
        if probe.resume.running:
            raise _RefusedError("the resume order test is running")
        if not hass.services.has_service(EASEE_DOMAIN, SERVICE_DYNAMIC_LIMIT):
            raise _RefusedError(f"easee.{SERVICE_DYNAMIC_LIMIT} is not available")
        chargers = list(probe.chargers.values())
        if not chargers:
            raise _RefusedError("no Easee charger is watched")
        charger = chargers[0]
        limit, seen = self._ready(charger)
        style = probe.split_style()
        try:
            data, target = build_call(style, charger.device_id, charger.serial)
        except HomeAssistantError as err:
            raise _RefusedError(f"cannot name {charger.label} with {style}: {err}") from err
        return {
            "charger": charger,
            "limit_a": limit,
            "seen": seen,
            "addressed_by": style,
            "data": data,
            "target": target,
        }

    # ------------------------------------------------------------------ recording

    def _rel(self) -> float:
        return round(time.monotonic() - self._t0, 1)

    def _row(self, charger: Charger, window: str) -> list[Any]:
        hass = self.probe.hass
        status = charger.state(hass, "status")
        reason = charger.state(hass, "reason_no_current")
        smart = hass.states.get(self._smart_entity) if self._smart_entity else None
        return [
            self._rel(),
            window,
            status.state if status else None,
            _power_w(charger.state(hass, "power")),
            charger.number(hass, "current"),
            charger.number(hass, "dynamic_limit"),
            charger.number(hass, "output_limit"),
            reason.state if reason else None,
            smart.state if smart else None,
            charger.number(hass, "session_energy"),
        ]

    def _sample(self, rec: dict[str, Any], charger: Charger) -> None:
        """Add a row when anything changed since the last row."""
        row = self._row(charger, self._window)
        if self._last_row is None or self._last_row[1:] != row[1:]:
            rec["timeline"].append(row)
            self._last_row = row
        rec["polls"] += 1

    async def _wait(self, seconds: float) -> bool:
        """Sleep, or return True at once when the test is aborted."""
        try:
            async with asyncio.timeout(seconds):
                await self._abort.wait()
        except TimeoutError:
            return False
        return True

    async def _watch(
        self, rec: dict[str, Any], charger: Charger, window: str, seconds: float
    ) -> bool:
        """Sample every ZERO_POLL_S for seconds. Return True if aborted."""
        self._window = window
        end = time.monotonic() + seconds
        self._sample(rec, charger)
        while (remaining := end - time.monotonic()) > 0:
            aborted = await self._wait(min(ZERO_POLL_S, remaining))
            self._sample(rec, charger)
            if aborted:
                return True
        return False

    async def _call(
        self,
        rec: dict[str, Any],
        name: str,
        data: dict[str, Any],
        target: dict[str, Any] | None,
        *,
        allow_zero: bool = False,
    ) -> bool:
        """Send one set_charger_dynamic_limit. Record it; return False on any error."""
        call: dict[str, Any] = {
            "name": name,
            "service": f"{EASEE_DOMAIN}.{SERVICE_DYNAMIC_LIMIT}",
            "data": dict(data),
            "target": dict(target) if target else None,
            "sent_at": dt_util.now().isoformat(timespec="seconds"),
            "sent_at_s": self._rel(),
        }
        rec["calls"].append(call)
        t0 = time.perf_counter()
        try:
            async with asyncio.timeout(ZERO_CALL_TIMEOUT_S):
                await async_call_easee(
                    self.probe.hass,
                    SERVICE_DYNAMIC_LIMIT,
                    dict(data),
                    dict(target) if target else None,
                    allow_zero=allow_zero,
                )
        except Exception as err:  # any failure: the caller restores at once
            call["ok"] = False
            call["error"] = f"{type(err).__name__}: {err}"
            rec["errors"].append(f"{name}: {call['error']}")
            _LOGGER.error("0 A limit test: %s call failed: %s", name, err)
            return False
        call["ok"] = True
        call["call_ms"] = round((time.perf_counter() - t0) * 1000, 1)
        _LOGGER.info("0 A limit test: %s sent %s", name, data)
        return True

    async def _restore(
        self,
        rec: dict[str, Any],
        charger: Charger,
        data: dict[str, Any],
        target: dict[str, Any] | None,
    ) -> bool:
        """Send the recorded limit with no time to live. One retry."""
        hass = self.probe.hass
        self._window = "restored"
        if rec["windows"].get("restored_at_s") is None:
            rec["windows"]["restored_at_s"] = self._rel()
        rec["easee_cache_before_restore"] = easee_cached_charger_limit(hass, charger.serial)
        for attempt in (1, 2):
            if await self._call(rec, f"restore (attempt {attempt})", data, target):
                rec["restored_how"] = "call accepted"
                return True
            if attempt == 1:
                await asyncio.sleep(RETRY_PAUSE_S)
        # easee_hass refuses (AttributeError) a value it already holds, so a 0 A call that
        # never took effect makes both restores fail although the charger is fine.
        reported = charger.number(hass, "dynamic_limit")
        rec["after_failed_restore"] = {
            "reported_limit_a": reported,
            "easee_hass_holds": easee_cached_charger_limit(hass, charger.serial),
        }
        if reported is not None and abs(reported - data["current"]) < LIMIT_TOLERANCE_A:
            rec["restored_how"] = (
                f"both calls failed, but the charger reports {reported} A, the recorded limit"
            )
            return True
        rec["restored_how"] = "failed"
        return False

    async def _settle(self, charger: Charger, value: float) -> None:
        """After an abort: give the reported limit a few seconds to follow the restore (it
        took about 1 s on the real home), so the end check reads the new value."""
        end = time.monotonic() + SETTLE_S
        while time.monotonic() < end:
            reported = charger.number(self.probe.hass, "dynamic_limit")
            if reported is not None and abs(reported - value) < LIMIT_TOLERANCE_A:
                return
            await asyncio.sleep(0.25)

    async def _run(self, plan: dict[str, Any]) -> None:
        hass = self.probe.hass
        charger: Charger = plan["charger"]
        target: dict[str, Any] | None = plan["target"]
        self._smart_entity = smart_charging_entity(charger)
        status = charger.state(hass, "status")
        rec: dict[str, Any] = {
            "started": dt_util.now().isoformat(timespec="seconds"),
            "charger": charger.label,
            "limit_entity": charger.roles.get("dynamic_limit"),
            "limit_at_press_a": plan["limit_a"],
            "limit_before_a": None,  # read again just before 0 A is sent
            "restored_value_a": None,
            "action": {
                "service": f"{EASEE_DOMAIN}.{SERVICE_DYNAMIC_LIMIT}",
                "addressed_by": plan["addressed_by"],
                "fields_listed_by_easee": self.probe.limit_fields,
                "zero": None,
                "restore": None,
                "target": dict(target) if target else None,
                "time_to_live": "none sent: easee_hass defaults to 0, no expiry",
            },
            "watch_s": {
                "baseline": ZERO_BASELINE_S,
                "zero": ZERO_WATCH_S,
                "restored": ZERO_RESTORE_WATCH_S,
                "poll": ZERO_POLL_S,
            },
            "before": {
                **plan["seen"],
                "smart_charging_entity": self._smart_entity,
                "status_attributes": dict(status.attributes) if status else None,
                "missing_or_disabled": {
                    role: next(
                        (
                            e["entity_id"]
                            for e in charger.entities
                            if e.get("role_guess") == role and e.get("disabled_by")
                        ),
                        None,
                    )
                    for role in READ_ROLES
                    if role not in charger.roles
                },
            },
            "windows": {"baseline_at_s": 0.0, "zero_at_s": None, "restored_at_s": None},
            "zero_call_accepted": None,
            "calls": [],
            "errors": [],
            "polls": 0,
            "timeline_columns": list(COLUMNS),
            "timeline": [],
            "result": None,
        }
        self.record = rec
        self._t0 = time.monotonic()
        self._last_row = None
        self._window = "baseline"
        self._notify(
            f"Started on {charger.label} (dynamic limit {plan['limit_a']} A). "
            f"{ZERO_BASELINE_S:.0f} s baseline, then 0 A for {ZERO_WATCH_S / 60:.0f} min, then "
            f"the limit back for {ZERO_RESTORE_WATCH_S / 60:.0f} min. Press the button again "
            "to put the limit back at once."
        )
        sent_zero = False
        restored = False
        restore_data: dict[str, Any] | None = None
        try:
            try:
                if not await self._watch(rec, charger, "baseline", ZERO_BASELINE_S):
                    try:  # read again: the value to put back is the one just before 0 A
                        limit, seen = self._ready(charger)
                    except _RefusedError as err:
                        rec["result"] = f"stopped before 0 A, nothing sent: {err}"
                    else:
                        rec["before_zero"] = seen
                        rec["limit_before_a"] = limit
                        zero_data = {**plan["data"], "current": 0}
                        restore_data = {**plan["data"], "current": _whole(limit)}
                        rec["restored_value_a"] = restore_data["current"]
                        rec["action"]["zero"] = zero_data
                        rec["action"]["restore"] = restore_data
                        rec["easee_cache_before_zero"] = easee_cached_charger_limit(
                            hass, charger.serial
                        )
                        # Written before the call: after a restart this says the charger may
                        # still be at 0 A. Nothing is sent then; the user puts it back.
                        self.running_info = {
                            "started": rec["started"],
                            "charger": charger.label,
                            "limit_before_a": restore_data["current"],
                            "zero": zero_data,
                            "restore": restore_data,
                            "target": rec["action"]["target"],
                        }
                        await self.probe.timeline.async_save()
                        sent_zero = True  # a failed or timed-out call may still reach Easee
                        rec["windows"]["zero_at_s"] = self._rel()
                        self._window = "zero"
                        if await self._call(rec, "0 A", zero_data, target, allow_zero=True):
                            rec["zero_call_accepted"] = True
                            await self._watch(rec, charger, "zero", ZERO_WATCH_S)
                        else:
                            rec["zero_call_accepted"] = False
                            rec["result"] = f"0 A call failed: {rec['errors'][-1]}"
            finally:
                if sent_zero and restore_data is not None:  # always, also on error or cancel
                    restored = await self._restore(rec, charger, restore_data, target)
            if restored and not self._abort.is_set():
                aborted = await self._watch(rec, charger, "restored", ZERO_RESTORE_WATCH_S)
                rec["windows"]["restored_watched_in_full"] = not aborted
            elif restored and restore_data is not None:
                await self._settle(charger, restore_data["current"])
            if rec["result"] is None:
                rec["result"] = f"aborted: {self.abort_reason}" if self._abort.is_set() else "done"
        except asyncio.CancelledError:
            rec["result"] = "cancelled (Home Assistant stopping)"
            raise
        except Exception as err:  # the restore was sent above whatever went wrong
            rec["result"] = f"error: {type(err).__name__}: {err}"
            rec["errors"].append(rec["result"])
            _LOGGER.exception("0 A limit test failed")
        finally:
            try:
                self._sample(rec, charger)  # the state at the end
            except Exception:  # keep the record and the report even if this fails
                _LOGGER.exception("0 A limit test: last sample failed")
            rec["ended"] = dt_util.now().isoformat(timespec="seconds")
            rec["windows"]["ended_at_s"] = self._rel()
            rec["restored"] = restored if sent_zero else "nothing was sent"
            rec["limit_at_end_a"] = charger.number(hass, "dynamic_limit")
            try:
                rec["summary"] = self.summarise(rec)
            except Exception as err:  # keep the record and the report even if this fails
                rec["summary"] = {}
                rec["errors"].append(f"summary failed: {type(err).__name__}: {err}")
                _LOGGER.exception("0 A limit test: summary failed")
            self.record = None
            if restored or not sent_zero:
                self.running_info = None
            self.tests = [*self.tests, rec][-TESTS_KEPT:]
            self.probe.timeline.schedule_save()
            self._report(rec, sent_zero, restored)

    # ------------------------------------------------------------------ results

    @staticmethod
    def summarise(rec: dict[str, Any]) -> dict[str, Any]:
        """What the charger reported at 0 A and whether it charged again by itself."""
        cols = rec["timeline_columns"]
        rows = [dict(zip(cols, r, strict=True)) for r in rec["timeline"]]
        windows = rec["windows"]
        t_zero = windows.get("zero_at_s")
        t_restore = windows.get("restored_at_s")
        restored_value = rec.get("restored_value_a")
        by_window = {
            w: [r for r in rows if r["window"] == w] for w in ("baseline", "zero", "restored")
        }
        starts = {"baseline": 0.0, "zero": t_zero, "restored": t_restore}
        zero_call = next((c for c in rec["calls"] if c["name"] == "0 A"), None)
        out: dict[str, Any] = {
            "limit_before_a": rec.get("limit_before_a"),
            "restored_value_a": restored_value,
            "restored": rec.get("restored"),
            "restored_how": rec.get("restored_how"),
            "zero_call_accepted": rec.get("zero_call_accepted"),
            "zero_call_ms": zero_call.get("call_ms") if zero_call else None,
            "zero_call_error": zero_call.get("error") if zero_call else None,
            "status_sequence": {w: _sequence(by_window[w], starts[w], "status") for w in by_window},
        }
        zero_rows = by_window["zero"]
        if t_zero is not None:
            stop = next((r for r in zero_rows if _stopped(r)), None)
            out["stopped_at_zero"] = stop is not None
            out["power_zero_after_s"] = _after(stop, t_zero)
            out["at_zero"] = {
                key: _distinct(zero_rows, col)
                for key, col in (
                    ("statuses", "status"),
                    ("reasons_no_current", "reason_no_current"),
                    ("dynamic_limits_a", "dynamic_limit_a"),
                    ("output_limits_a", "output_limit_a"),
                    ("currents_a", "current_a"),
                    ("smart_charging", "smart_charging"),
                )
            }
            zero_limit = next((r for r in zero_rows if r["dynamic_limit_a"] == 0), None)
            out["reported_zero_limit"] = zero_limit is not None
            out["reported_zero_limit_after_s"] = _after(zero_limit, t_zero)
            out["reason_sequence_zero"] = _sequence(zero_rows, t_zero, "reason_no_current")
        rest_rows = by_window["restored"]
        if t_restore is not None and rest_rows:
            back = next((r for r in rest_rows if _charging_again(r)), None)
            status_back = next((r for r in rest_rows if is_charging(r["status"])), None)
            limit_back = next(
                (
                    r
                    for r in rest_rows
                    if r["dynamic_limit_a"] is not None
                    and restored_value is not None
                    and abs(r["dynamic_limit_a"] - restored_value) < LIMIT_TOLERANCE_A
                ),
                None,
            )
            # Not seen, and the window was cut short (abort): unknown, not "no".
            full = windows.get("restored_watched_in_full", False)
            out["charging_back"] = True if back else (False if full else None)
            out["charging_back_after_s"] = _after(back, t_restore)
            out["status_charging_after_s"] = _after(status_back, t_restore)
            out["limit_back_after_s"] = _after(limit_back, t_restore)
            out["watched_after_restore_s"] = round(rest_rows[-1]["t_s"] - t_restore, 1)
            out["reason_sequence_restored"] = _sequence(rest_rows, t_restore, "reason_no_current")
        after_zero = [*zero_rows, *rest_rows]
        statuses = {r["status"] for r in after_zero}
        out["disconnected_seen"] = "disconnected" in statuses
        out["completed_seen"] = "completed" in statuses
        out["session_energy_reset_seen"] = _dropped(
            [r["session_energy_kwh"] for r in [*by_window["baseline"][-1:], *after_zero]]
        )
        out["session_end_seen"] = out["disconnected_seen"] or out["session_energy_reset_seen"]
        end_limit = rec.get("limit_at_end_a")
        out["limit_at_end_a"] = end_limit
        out["limit_back_at_end"] = (
            end_limit is not None
            and restored_value is not None
            and abs(end_limit - restored_value) < LIMIT_TOLERANCE_A
        )
        return out

    def _report(self, rec: dict[str, Any], sent_zero: bool, restored: bool) -> None:
        lines = [f"Result: {rec['result']}.", _line(rec)]
        if rec["errors"]:
            lines.append(f"Errors: {rec['errors']}")
        summary = rec.get("summary") or {}
        if sent_zero and not restored:
            lines.insert(
                0,
                f"**Putting the limit back failed. {rec['charger']} may still be at 0 A, and a "
                "charger dynamic limit sent with no time to live does not end by itself. Set "
                f"its dynamic limit back to {rec.get('restored_value_a')} A in the Easee app or "
                "with the probe's Charger dynamic limit number.**",
            )
            _LOGGER.error("0 A limit test could not put the limit back: %s", rec["calls"])
        elif sent_zero and not summary.get("limit_back_at_end"):
            lines.insert(
                0,
                f"**{rec['charger']} reports a dynamic limit of {rec.get('limit_at_end_a')} A at "
                f"the end, not the recorded {rec.get('restored_value_a')} A. Check it in the "
                "Easee app.**",
            )
        _LOGGER.warning("0 A limit test finished: %s", rec)
        self._notify("\n".join(lines))

    def details(self) -> dict[str, Any]:
        """Running test, refusals, the last test in full and earlier summaries."""
        earlier = [
            {k: t.get(k) for k in ("started", "charger", "result", "restored", "summary")}
            for t in self.tests[:-1]
        ]
        return {
            "interrupted_before_last_start": self.interrupted,
            "set_charger_dynamic_limit_fields": self.probe.limit_fields,
            "running": self.record,
            "refusals": list(self.refusals),
            "last": self.tests[-1] if self.tests else None,
            "earlier": earlier,
        }

    def answer(self) -> str:
        """Short answer from the last test."""
        if self.record is not None:
            return f"running on {self.record['charger']}, window {self._window}"
        last = self.tests[-1] if self.tests else None
        if self.refusals and (last is None or self.refusals[-1]["at"] >= last.get("ended", "")):
            return f"Refused: {self.refusals[-1]['why']}"
        if last is None:
            return "Not run yet: press Run 0 A limit test while a car charges"
        return f"{last['charger']} {str(last['result'])[:30]}; {_line(last)}"


# ---------------------------------------------------------------------- summary helpers


def _stopped(row: dict[str, Any]) -> bool:
    return row["power_w"] is not None and row["power_w"] <= POWER_ZERO_W


def _charging_again(row: dict[str, Any]) -> bool:
    """True when the row shows the car charging again."""
    if row["power_w"] is not None:
        return row["power_w"] > POWER_BACK_W
    return is_charging(row["status"])


def _after(row: dict[str, Any] | None, start: float | None) -> float | None:
    if row is None or start is None:
        return None
    return round(max(row["t_s"] - start, 0.0), 1)


def _distinct(rows: list[dict[str, Any]], key: str) -> list[Any]:
    """Values in the order first seen."""
    seen: list[Any] = []
    for row in rows:
        if row[key] not in seen:
            seen.append(row[key])
    return seen


def _sequence(rows: list[dict[str, Any]], start: float | None, key: str) -> list[list[Any]]:
    """[seconds after start, value] for each change of key."""
    if start is None:
        return []
    out: list[list[Any]] = []
    for row in rows:
        if not out or out[-1][1] != row[key]:
            out.append([round(max(row["t_s"] - start, 0.0), 1), row[key]])
    return out


def _dropped(values: list[Any]) -> bool:
    """True when a number falls (session energy resets when a new session starts)."""
    last: float | None = None
    for value in values:
        if value is None:
            continue
        if last is not None and value < last - 0.01:
            return True
        last = value
    return False


def _line(rec: dict[str, Any]) -> str:
    """One short line for the answer and the notification."""
    s = rec.get("summary") or {}
    if rec["windows"].get("zero_at_s") is None:
        return "0 A not sent"
    if rec.get("zero_call_accepted") is None:
        text = "0 A call cut off"
    elif not rec.get("zero_call_accepted"):
        text = "0 A call FAILED"
    else:
        text = f"0 A accepted, reported 0: {'yes' if s.get('reported_zero_limit') else 'no'}"
    at_zero = s.get("at_zero") or {}
    text += f", power 0 after {s.get('power_zero_after_s')} s"
    statuses = "/".join(str(v) for v in at_zero.get("statuses", []))
    reasons = "/".join(str(v) for v in at_zero.get("reasons_no_current", []))
    text += f", at 0 A: {statuses or '?'} ({reasons or '?'})"
    value = rec.get("restored_value_a")
    text += f"; back to {value} A " + ("ok" if rec.get("restored") is True else "FAILED")
    if s.get("charging_back"):
        text += f", charging again after {s.get('charging_back_after_s')} s"
    elif s.get("charging_back") is False:
        text += f", NOT charging again within {s.get('watched_after_restore_s')} s"
    elif rec.get("restored") is True:
        text += ", not watched after the restore"
    if s.get("session_end_seen") or s.get("completed_seen"):
        text += ", session end/completed seen"
    return text
