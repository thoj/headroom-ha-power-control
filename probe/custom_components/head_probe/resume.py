"""Manual resume order test: does a dynamic limit sent right after resume survive?

On the real home easee.action_command resume set the charger dynamic limit to 32 A about 2 s
after the call, whatever it was before the pause. Headroom resumes first and sends its own
limit at the next 10 s step. This test checks what happens when the limit is sent at once.

Runs only when its button is pressed, on the first watched charger (the one picked in setup),
and only while it charges. It reads the charger's dynamic limit L0, records 20 s, sends pause,
records 45 s, sends resume and, as soon as that call returns, set_charger_dynamic_limit X (8 A,
or 7 A when L0 is 8 A; no time to live). It records every second for 90 s, then sends L0 back.

L0 is sent back whenever the pause was attempted. If the charger may still be paused (resume
not sent, or it failed), resume is sent first and the reported limit is given up to 10 s to
change. One retry each. After a restart nothing is sent: a marker written just before the
pause makes the next start warn that the charger may still be paused or at X.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections import deque
from typing import TYPE_CHECKING, Any

from homeassistant.components import persistent_notification
from homeassistant.core import Event, EventStateChangedData, State, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.event import async_track_state_change_event
from homeassistant.util import dt as dt_util

from .circuit import is_charging
from .const import (
    DOMAIN,
    EASEE_RESUME_A,
    POWER_BACK_KW,
    POWER_UNITS,
    POWER_ZERO_KW,
    RESUME_ORDER_BASELINE_S,
    RESUME_ORDER_CALL_TIMEOUT_S,
    RESUME_ORDER_PAUSE_WATCH_S,
    RESUME_ORDER_POLL_S,
    RESUME_ORDER_SETTLE_S,
    RESUME_ORDER_STOP_WAIT_S,
    RESUME_ORDER_WATCH_S,
    RESUME_ORDER_X_A,
    RESUME_ORDER_X_ALT_A,
)
from .easee import (
    CHARGER_MIN_A,
    EASEE_DOMAIN,
    SERVICE_ACTION_COMMAND,
    SERVICE_DYNAMIC_LIMIT,
    async_call_easee,
    build_call,
)
from .timeline import UNUSABLE
from .zero import easee_cached_charger_limit, smart_charging_entity

if TYPE_CHECKING:
    from .probe import Charger, Probe

_LOGGER = logging.getLogger(__name__)

TESTS_KEPT = 5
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
)
# Roles whose every change is also recorded as an event, so a value that lasts less than one
# poll (X overwritten within a second, say) is still seen.
EVENT_ROLES = ("dynamic_limit", "status", "reason_no_current", "output_limit")
EVENT_COLUMNS = ("t_s", "window", "role", "state")
WINDOWS = ("baseline", "paused", "after_resume", "restore")
POWER_ZERO_W = POWER_ZERO_KW * 1000
POWER_BACK_W = POWER_BACK_KW * 1000
LIMIT_TOLERANCE_A = 0.05
RETRY_PAUSE_S = 5.0  # between the two tries of a restore call
SETTLE_POLL_S = 0.25  # how often the reported limit is read while waiting for it
SUMMARY_KEYS = ("started", "ended", "charger", "result", "restored", "summary")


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


def _same(a: float | None, b: float | None) -> bool:
    return a is not None and b is not None and abs(a - b) < LIMIT_TOLERANCE_A


def pick_x(limit: float) -> int:
    """The limit sent after resume: 8 A, or 7 A when the limit before the test is 8 A, so it
    differs from the limit before, from 32 A, and is never below 6 A."""
    return RESUME_ORDER_X_ALT_A if _same(limit, RESUME_ORDER_X_A) else RESUME_ORDER_X_A


class _RefusedError(Exception):
    """The resume order test cannot start."""


class ResumeOrderTest:
    """Pause, resume plus X at once, record 90 s, send the limit from before back."""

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
        self._resume_pc: float | None = None
        self._last_row: list[Any] | None = None
        self._last_event: dict[str, Any] = {}
        self._roles_by_entity: dict[str, str] = {}
        self._smart_entity: str | None = None
        self.tests: list[dict[str, Any]] = []
        self.interrupted: dict[str, Any] | None = None
        self.running_info: dict[str, Any] | None = None
        probe.timeline.providers["resume_order_tests"] = lambda: self.tests
        probe.timeline.providers["resume_order_running"] = lambda: self.running_info

    @property
    def running(self) -> bool:
        """True while a test is running."""
        return self.task is not None and not self.task.done()

    def _notify(self, message: str) -> None:
        persistent_notification.async_create(
            self.probe.hass,
            message,
            title="Headroom probe: resume order test",
            notification_id=f"{DOMAIN}_resume_order",
        )

    @callback
    def restore(self) -> None:
        """After the timeline's store is loaded: take the finished tests, and say so if a
        test was cut off. Nothing is sent by itself."""
        self.tests = list(self.probe.timeline.loaded.get("resume_order_tests", []))[-TESTS_KEPT:]
        self.interrupted = self.probe.timeline.loaded.get("resume_order_running")
        if not (cut := self.interrupted):
            return
        _LOGGER.error(
            "A resume order test on %s started %s was cut off after pause was sent and before "
            "the limit was put back. Nothing is sent now. Check that the charger is resumed and "
            "set its dynamic limit back to %s A by hand",
            cut.get("charger"),
            cut.get("started"),
            cut.get("limit_before_a"),
        )
        self._notify(
            f"**A resume order test on {cut.get('charger')} started {cut.get('started')} was "
            "cut off after pause was sent and before the limit was put back.** Nothing was "
            "sent after the restart. The charger may still be paused, or left at "
            f"{cut.get('x_a')} A or 32 A (sent with no time to live, so it does not end by "
            "itself). Check in the Easee app now that the charger is resumed, and set its "
            f"dynamic limit back to {cut.get('limit_before_a')} A by hand (the probe's Charger "
            "dynamic limit number does that for the charger picked in setup)."
        )

    # ------------------------------------------------------------------ control

    async def async_press(self) -> None:
        """Start a test, or abort the running one (which puts the limit back at once)."""
        if self.running:
            self.abort("button pressed again")
            return
        try:
            plan = self._check_start()
        except _RefusedError as err:
            self.refusals.append(
                {"at": dt_util.now().isoformat(timespec="seconds"), "why": str(err)}
            )
            _LOGGER.warning("Resume order test refused: %s", err)
            self._notify(f"Refused: {err}")
            return
        self.charger = plan["charger"]
        self.abort_reason = None
        self._abort = asyncio.Event()
        self.task = self.probe.hass.async_create_background_task(
            self._run(plan), f"{DOMAIN} resume order test"
        )

    @callback
    def abort(self, reason: str) -> None:
        """Stop at once. The runner then resumes if needed and sends the limit back."""
        if self.running and not self._abort.is_set():
            self.abort_reason = reason
            self._abort.set()
            _LOGGER.warning("Resume order test aborting: %s", reason)

    async def async_stop(self, reason: str) -> None:
        """Abort and wait until the limit was put back (unload, Home Assistant stop)."""
        if self.task is None or self.task.done():
            return
        self.abort(reason)
        _done, pending = await asyncio.wait({self.task}, timeout=RESUME_ORDER_STOP_WAIT_S)
        if pending:
            _LOGGER.error("Resume order test did not finish within %s s", RESUME_ORDER_STOP_WAIT_S)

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
        if probe.zero.running:
            raise _RefusedError("the 0 A limit test is running")
        for service in (SERVICE_ACTION_COMMAND, SERVICE_DYNAMIC_LIMIT):
            if not hass.services.has_service(EASEE_DOMAIN, service):
                raise _RefusedError(f"easee.{service} is not available")
        options = probe.action_command_options
        if options and not {"pause", "resume"} <= set(options):
            raise _RefusedError(f"easee.action_command does not list pause and resume: {options}")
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
        """Seconds since the test started, for rows, events and windows alike."""
        return round(time.monotonic() - self._t0, 2)

    def _ms_from_resume(self, pc: float) -> float | None:
        if self._resume_pc is None:
            return None
        return round((pc - self._resume_pc) * 1000, 1)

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
        ]

    def _sample(self, rec: dict[str, Any], charger: Charger) -> None:
        """Add a row when anything changed since the last row."""
        row = self._row(charger, self._window)
        if self._last_row is None or self._last_row[1:] != row[1:]:
            rec["timeline"].append(row)
            self._last_row = row
        rec["polls"] += 1

    @callback
    def _on_change(self, event: Event[EventStateChangedData]) -> None:
        """Every change of the limit, status, reason and output limit, timed to 0.01 s on
        the same clock as the rows (the callback runs as the state is written)."""
        if (rec := self.record) is None:
            return
        role = self._roles_by_entity.get(event.data["entity_id"])
        new = event.data["new_state"]
        if role is None:
            return
        value = new.state if new else None
        if self._last_event.get(role) == value:
            return  # attribute-only change
        self._last_event[role] = value
        rec["events"].append([self._rel(), self._window, role, value])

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
        """Sample every RESUME_ORDER_POLL_S for seconds. Return True if aborted."""
        self._window = window
        end = time.monotonic() + seconds
        self._sample(rec, charger)
        while (remaining := end - time.monotonic()) > 0:
            aborted = await self._wait(min(RESUME_ORDER_POLL_S, remaining))
            self._sample(rec, charger)
            if aborted:
                return True
        return False

    async def _call(
        self,
        rec: dict[str, Any],
        name: str,
        service: str,
        data: dict[str, Any],
        target: dict[str, Any] | None = None,
    ) -> bool:
        """Send one Easee action through the guard. Record it; return False on any error."""
        call: dict[str, Any] = {
            "name": name,
            "service": f"{EASEE_DOMAIN}.{service}",
            "data": dict(data),
            "target": dict(target) if target else None,
            "sent_at": dt_util.now().isoformat(timespec="seconds"),
            "sent_at_s": self._rel(),
        }
        rec["calls"].append(call)
        t0 = time.perf_counter()
        call["ms_from_resume_call"] = self._ms_from_resume(t0)
        try:
            async with asyncio.timeout(RESUME_ORDER_CALL_TIMEOUT_S):
                await async_call_easee(
                    self.probe.hass, service, dict(data), dict(target) if target else None
                )
        except Exception as err:  # any failure: the caller restores
            call["ok"] = False
            call["error"] = f"{type(err).__name__}: {err}"
            rec["errors"].append(f"{name}: {call['error']}")
            _LOGGER.error("Resume order test: %s call failed: %s", name, err)
            return False
        t1 = time.perf_counter()
        call["ok"] = True
        call["call_ms"] = round((t1 - t0) * 1000, 1)
        call["returned_ms_from_resume_call"] = self._ms_from_resume(t1)
        _LOGGER.info("Resume order test: %s sent %s", name, data)
        return True

    async def _retry(
        self,
        rec: dict[str, Any],
        name: str,
        service: str,
        data: dict[str, Any],
        target: dict[str, Any] | None = None,
    ) -> bool:
        """One call with one retry."""
        for attempt in (1, 2):
            if await self._call(rec, f"{name} (attempt {attempt})", service, data, target):
                return True
            if attempt == 1:
                await asyncio.sleep(RETRY_PAUSE_S)
        return False

    async def _settle(self, charger: Charger, before: float | None) -> float | None:
        """After a restore resume: wait up to RESUME_ORDER_SETTLE_S for the reported limit to
        change from what it was before the resume (it took about 2 s on the real home), so
        the limit sent next is not overwritten. Return the seconds it took, None if it did
        not change."""
        start = time.monotonic()
        end = start + RESUME_ORDER_SETTLE_S
        while time.monotonic() < end:
            reported = charger.number(self.probe.hass, "dynamic_limit")
            if reported is not None and not _same(reported, before):
                return round(time.monotonic() - start, 2)
            await asyncio.sleep(SETTLE_POLL_S)
        return None

    async def _restore(
        self,
        rec: dict[str, Any],
        charger: Charger,
        command: dict[str, Any],
        restore_data: dict[str, Any],
        target: dict[str, Any] | None,
        *,
        needs_resume: bool,
    ) -> bool:
        """Resume first if the charger may still be paused, then send L0. One retry each."""
        hass = self.probe.hass
        self._window = "restore"
        rec["windows"]["restore_at_s"] = self._rel()
        info: dict[str, Any] = {"resumed_first": needs_resume}
        rec["restore"] = info
        resume_ok = True
        if needs_resume:
            before = charger.number(hass, "dynamic_limit")
            info["limit_before_resume_a"] = before
            resume_ok = await self._retry(
                rec,
                "restore resume",
                SERVICE_ACTION_COMMAND,
                {**command, SERVICE_ACTION_COMMAND: "resume"},
            )
            info["resume_ok"] = resume_ok
            if resume_ok:
                info["limit_changed_after_s"] = await self._settle(charger, before)
                info["limit_after_resume_a"] = charger.number(hass, "dynamic_limit")
        rec["easee_cache_before_restore"] = easee_cached_charger_limit(hass, charger.serial)
        limit_ok = await self._retry(
            rec, "restore limit", SERVICE_DYNAMIC_LIMIT, restore_data, target
        )
        if not limit_ok:
            # easee_hass refuses (AttributeError) a value it already holds with no time to
            # live, so both calls fail when the charger already has L0.
            reported = charger.number(hass, "dynamic_limit")
            info["after_failed_restore"] = {
                "reported_limit_a": reported,
                "easee_hass_holds": easee_cached_charger_limit(hass, charger.serial),
            }
            limit_ok = _same(reported, restore_data["current"])
            info["limit_how"] = (
                f"both calls failed, but the charger reports {reported} A, the recorded limit"
                if limit_ok
                else "failed"
            )
        else:
            info["limit_how"] = "call accepted"
        info["limit_ok"] = limit_ok
        return resume_ok and limit_ok

    async def _run(self, plan: dict[str, Any]) -> None:
        hass = self.probe.hass
        charger: Charger = plan["charger"]
        target: dict[str, Any] | None = plan["target"]
        command = {"device_id": charger.device_id}
        self._smart_entity = smart_charging_entity(charger)
        status = charger.state(hass, "status")
        rec: dict[str, Any] = {
            "started": dt_util.now().isoformat(timespec="seconds"),
            "charger": charger.label,
            "limit_entity": charger.roles.get("dynamic_limit"),
            "limit_at_press_a": plan["limit_a"],
            "limit_before_a": None,  # L0: read again just before pause
            "x_a": None,
            "restored_value_a": None,
            "action": {
                "pause_resume": f"{EASEE_DOMAIN}.{SERVICE_ACTION_COMMAND} with device_id",
                "limit": f"{EASEE_DOMAIN}.{SERVICE_DYNAMIC_LIMIT}",
                "limit_addressed_by": plan["addressed_by"],
                "fields_listed_by_easee": self.probe.limit_fields,
                "target": dict(target) if target else None,
                "time_to_live": "none sent: easee_hass defaults to 0, no expiry",
                "x": None,
                "restore": None,
            },
            "watch_s": {
                "baseline": RESUME_ORDER_BASELINE_S,
                "paused": RESUME_ORDER_PAUSE_WATCH_S,
                "after_resume": RESUME_ORDER_WATCH_S,
                "poll": RESUME_ORDER_POLL_S,
            },
            "before": {
                **plan["seen"],
                "smart_charging_entity": self._smart_entity,
                "status_attributes": dict(status.attributes) if status else None,
            },
            "windows": {
                "baseline_at_s": 0.0,
                "paused_at_s": None,
                "resume_at_s": None,
                "restore_at_s": None,
            },
            "pause_ok": None,
            "resume_ok": None,
            "x_ok": None,
            "calls": [],
            "errors": [],
            "polls": 0,
            "timeline_columns": list(COLUMNS),
            "timeline": [],
            "event_columns": list(EVENT_COLUMNS),
            "events": [],
            "result": None,
        }
        self.record = rec
        self._t0 = time.monotonic()
        self._resume_pc = None
        self._last_row = None
        self._window = "baseline"
        self._roles_by_entity = {
            charger.roles[role]: role for role in EVENT_ROLES if role in charger.roles
        }
        self._last_event = {
            role: s.state if (s := charger.state(hass, role)) else None for role in EVENT_ROLES
        }
        unsub = async_track_state_change_event(hass, list(self._roles_by_entity), self._on_change)
        self._notify(
            f"Started on {charger.label} (dynamic limit {plan['limit_a']} A). "
            f"{RESUME_ORDER_BASELINE_S:.0f} s baseline, pause for "
            f"{RESUME_ORDER_PAUSE_WATCH_S:.0f} s, then resume with a limit sent right after, "
            f"{RESUME_ORDER_WATCH_S:.0f} s watch, then the limit back. Press the button again "
            "to resume and put the limit back at once."
        )
        sent_pause = False
        restored = False
        restore_data: dict[str, Any] | None = None
        try:
            try:
                if not await self._watch(rec, charger, "baseline", RESUME_ORDER_BASELINE_S):
                    try:  # read again: the value to put back is the one just before pause
                        limit, seen = self._ready(charger)
                    except _RefusedError as err:
                        rec["result"] = f"stopped before pause, nothing sent: {err}"
                    else:
                        rec["before_pause"] = seen
                        rec["limit_before_a"] = limit
                        x = pick_x(limit)
                        rec["x_a"] = x
                        x_data = {**plan["data"], "current": x}
                        restore_data = {**plan["data"], "current": _whole(limit)}
                        rec["restored_value_a"] = restore_data["current"]
                        rec["action"]["x"] = x_data
                        rec["action"]["restore"] = restore_data
                        # Written before the call: after a restart this says the charger may
                        # still be paused or at X. Nothing is sent then; the user checks it.
                        self.running_info = {
                            "started": rec["started"],
                            "charger": charger.label,
                            "limit_before_a": restore_data["current"],
                            "x_a": x,
                            "restore": restore_data,
                            "target": rec["action"]["target"],
                        }
                        await self.probe.timeline.async_save()
                        sent_pause = True  # a failed or timed-out call may still reach Easee
                        rec["windows"]["paused_at_s"] = self._rel()
                        self._window = "paused"
                        rec["pause_ok"] = await self._call(
                            rec,
                            "pause",
                            SERVICE_ACTION_COMMAND,
                            {**command, SERVICE_ACTION_COMMAND: "pause"},
                        )
                        if not rec["pause_ok"]:
                            rec["result"] = f"pause call failed: {rec['errors'][-1]}"
                        elif not await self._watch(
                            rec, charger, "paused", RESUME_ORDER_PAUSE_WATCH_S
                        ):
                            await self._resume_then_x(rec, charger, command, x_data, target)
                            if rec["resume_ok"]:
                                aborted = await self._watch(
                                    rec, charger, "after_resume", RESUME_ORDER_WATCH_S
                                )
                                rec["windows"]["after_resume_watched_in_full"] = not aborted
            finally:
                if sent_pause and restore_data is not None:  # always, also on error or cancel
                    # Resume again unless resume was accepted: the charger may still be paused.
                    restored = await self._restore(
                        rec,
                        charger,
                        command,
                        restore_data,
                        target,
                        needs_resume=not rec["resume_ok"],
                    )
            if restored:
                await self._settle_on(charger, restore_data)
            if rec["result"] is None:
                rec["result"] = f"aborted: {self.abort_reason}" if self._abort.is_set() else "done"
        except asyncio.CancelledError:
            rec["result"] = "cancelled (Home Assistant stopping)"
            raise
        except Exception as err:  # the restore was sent above whatever went wrong
            rec["result"] = f"error: {type(err).__name__}: {err}"
            rec["errors"].append(rec["result"])
            _LOGGER.exception("Resume order test failed")
        finally:
            unsub()
            try:
                self._sample(rec, charger)  # the state at the end
            except Exception:  # keep the record and the report even if this fails
                _LOGGER.exception("Resume order test: last sample failed")
            rec["ended"] = dt_util.now().isoformat(timespec="seconds")
            rec["windows"]["ended_at_s"] = self._rel()
            rec["restored"] = restored if sent_pause else "nothing was sent"
            rec["limit_at_end_a"] = charger.number(hass, "dynamic_limit")
            try:
                rec["summary"] = self.summarise(rec)
            except Exception as err:  # keep the record and the report even if this fails
                rec["summary"] = {}
                rec["errors"].append(f"summary failed: {type(err).__name__}: {err}")
                _LOGGER.exception("Resume order test: summary failed")
            self.record = None
            if restored or not sent_pause:
                self.running_info = None
            earlier = [{k: t.get(k) for k in SUMMARY_KEYS} for t in self.tests]
            self.tests = [*earlier, rec][-TESTS_KEPT:]
            self.probe.timeline.schedule_save()
            self._report(rec, sent_pause, restored)

    async def _resume_then_x(
        self,
        rec: dict[str, Any],
        charger: Charger,
        command: dict[str, Any],
        x_data: dict[str, Any],
        target: dict[str, Any] | None,
    ) -> None:
        """Send resume and, the moment it returns, X. Nothing else runs in between: no
        sample, no save, no sleep. rec["resume_ok"] says whether resume was accepted."""
        self._window = "after_resume"
        rec["windows"]["resume_at_s"] = self._rel()
        rec["limit_before_resume_a"] = charger.number(self.probe.hass, "dynamic_limit")
        self._resume_pc = time.perf_counter()
        rec["resume_ok"] = await self._call(
            rec, "resume", SERVICE_ACTION_COMMAND, {**command, SERVICE_ACTION_COMMAND: "resume"}
        )
        if not rec["resume_ok"]:
            rec["result"] = f"resume call failed: {rec['errors'][-1]}"
            return
        rec["x_ok"] = await self._call(rec, "X", SERVICE_DYNAMIC_LIMIT, x_data, target)
        if not rec["x_ok"]:
            rec["result"] = f"X call failed (resume was accepted): {rec['errors'][-1]}"

    async def _settle_on(self, charger: Charger, restore_data: dict[str, Any] | None) -> None:
        """Give the reported limit a few seconds to show L0, so the end check reads it."""
        if restore_data is None:
            return
        end = time.monotonic() + RESUME_ORDER_SETTLE_S
        while time.monotonic() < end:
            if _same(charger.number(self.probe.hass, "dynamic_limit"), restore_data["current"]):
                return
            await asyncio.sleep(SETTLE_POLL_S)

    # ------------------------------------------------------------------ results

    @staticmethod
    def summarise(rec: dict[str, Any]) -> dict[str, Any]:
        """The limit after resume, whether X survived, when 32 showed, charging back."""
        cols = rec["timeline_columns"]
        rows = [dict(zip(cols, r, strict=True)) for r in rec["timeline"]]
        events = [dict(zip(rec["event_columns"], e, strict=True)) for e in rec["events"]]
        windows = rec["windows"]
        x = rec.get("x_a")
        calls = {c["name"]: c for c in rec["calls"]}
        resume_call = calls.get("resume")
        x_call = calls.get("X")
        out: dict[str, Any] = {
            "limit_before_a": rec.get("limit_before_a"),
            "x_a": x,
            "restored_value_a": rec.get("restored_value_a"),
            "restored": rec.get("restored"),
            "restore": rec.get("restore"),
            "pause_ok": rec.get("pause_ok"),
            "resume_ok": rec.get("resume_ok"),
            "x_ok": rec.get("x_ok"),
            "resume_call_ms": resume_call.get("call_ms") if resume_call else None,
            "x_sent_ms_after_resume_call": (x_call.get("ms_from_resume_call") if x_call else None),
            "x_returned_ms_after_resume_call": (
                x_call.get("returned_ms_from_resume_call") if x_call else None
            ),
            "status_sequence": {},
        }
        starts = {
            "baseline": windows.get("baseline_at_s"),
            "paused": windows.get("paused_at_s"),
            "after_resume": windows.get("resume_at_s"),
            "restore": windows.get("restore_at_s"),
        }
        for window, start in starts.items():
            out["status_sequence"][window] = _merged(rows, events, window, start, "status")
        t_resume = starts["after_resume"]
        if t_resume is None or not rec.get("resume_ok"):
            return out
        before = rec.get("limit_before_resume_a")
        seq = _merged(rows, events, "after_resume", t_resume, "dynamic_limit", first=before)
        out["limit_after_resume_sequence"] = seq
        final = seq[-1][1] if seq else None
        full = windows.get("after_resume_watched_in_full", False)
        out["final_limit_a"] = final
        out["after_resume_watched_in_full"] = full
        out["x_survived"] = _same(final, x) if full else None
        out["x_seen"] = any(_same(v, x) for _t, v in seq)
        out["x_settled_after_s"] = seq[-1][0] if _same(final, x) else None
        times_32 = [t for t, v in seq if _same(v, EASEE_RESUME_A)]
        out["saw_32"] = bool(times_32)
        out["saw_32_after_s"] = times_32[0] if times_32 else None
        out["saw_32_times_s"] = times_32
        after = [r for r in rows if r["window"] == "after_resume"]
        back = next((r for r in after if _charging_again(r)), None)
        status_back = next((r for r in after if is_charging(r["status"])), None)
        out["charging_back"] = True if back else (False if full else None)
        out["charging_back_after_s"] = _after(back, t_resume)
        out["status_charging_after_s"] = _after(status_back, t_resume)
        out["reason_sequence_after_resume"] = _merged(
            rows, events, "after_resume", t_resume, "reason_no_current"
        )
        out["output_limit_sequence_after_resume"] = _merged(
            rows, events, "after_resume", t_resume, "output_limit"
        )
        if after:
            out["watched_after_resume_s"] = round(after[-1]["t_s"] - t_resume, 1)
        end_limit = rec.get("limit_at_end_a")
        out["limit_at_end_a"] = end_limit
        out["limit_back_at_end"] = _same(end_limit, rec.get("restored_value_a"))
        return out

    def _report(self, rec: dict[str, Any], sent_pause: bool, restored: bool) -> None:
        lines = [f"Result: {rec['result']}.", _line(rec)]
        if rec["errors"]:
            lines.append(f"Errors: {rec['errors']}")
        summary = rec.get("summary") or {}
        if sent_pause and not restored:
            lines.insert(
                0,
                f"**Putting {rec['charger']} back failed. Check in the Easee app that it is "
                "resumed, and set its dynamic limit back to "
                f"{rec.get('restored_value_a')} A (the probe's Charger dynamic limit number does "
                "that).**",
            )
            _LOGGER.error("Resume order test could not put the charger back: %s", rec["calls"])
        elif sent_pause and not summary.get("limit_back_at_end", True):
            lines.insert(
                0,
                f"**{rec['charger']} reports a dynamic limit of {rec.get('limit_at_end_a')} A at "
                f"the end, not the recorded {rec.get('restored_value_a')} A. Check it in the "
                "Easee app.**",
            )
        _LOGGER.warning("Resume order test finished: %s", rec)
        self._notify("\n".join(lines))

    def details(self) -> dict[str, Any]:
        """Running test, refusals, the last test in full and earlier summaries."""
        return {
            "interrupted_before_last_start": self.interrupted,
            "running": self.record,
            "refusals": list(self.refusals),
            "last": self.tests[-1] if self.tests else None,
            "earlier": [{k: t.get(k) for k in SUMMARY_KEYS} for t in self.tests[:-1]],
        }

    def answer(self) -> str:
        """Short answer from the last test."""
        if self.record is not None:
            return f"running on {self.record['charger']}, window {self._window}"
        last = self.tests[-1] if self.tests else None
        if self.refusals and (last is None or self.refusals[-1]["at"] >= last.get("ended", "")):
            return f"Refused: {self.refusals[-1]['why']}"
        if last is None:
            return "Not run yet: press Run resume order test while a car charges"
        return f"{last['charger']} {str(last['result'])[:30]}; {_line(last)}"


# ---------------------------------------------------------------------- summary helpers

COLUMN_OF = {
    "status": "status",
    "dynamic_limit": "dynamic_limit_a",
    "reason_no_current": "reason_no_current",
    "output_limit": "output_limit_a",
}
NUMERIC = frozenset({"dynamic_limit", "output_limit"})


def _merged(
    rows: list[dict[str, Any]],
    events: list[dict[str, Any]],
    window: str,
    start: float | None,
    role: str,
    *,
    first: Any = None,
) -> list[list[Any]]:
    """[seconds after start, value] for each change of role in window, from the 1 s rows.

    With first (the value at start, read just before the resume call) the change events are
    used instead: they are exact and complete, and catch a value that lasts less than a poll.
    The window's first row is no use as a start then: it is read after the X call returns.
    """
    if start is None:
        return []
    col = COLUMN_OF[role]
    if first is not None and any(e["role"] == role for e in events):
        points = [
            (e["t_s"], _num(e["state"]) if role in NUMERIC else e["state"])
            for e in events
            if e["window"] == window and e["role"] == role
        ]
    else:
        points = [(r["t_s"], r[col]) for r in rows if r["window"] == window]
    points.sort(key=lambda p: p[0])  # stable
    out: list[list[Any]] = [[0.0, first]] if first is not None else []
    for t, value in points:
        if value is None and role in NUMERIC:
            continue  # unavailable: keep the last known value
        if not out or out[-1][1] != value:
            out.append([round(max(t - start, 0.0), 2), value])
    return out


def _charging_again(row: dict[str, Any]) -> bool:
    """True when the row shows the car charging again."""
    if row["power_w"] is not None:
        return row["power_w"] > POWER_BACK_W
    return is_charging(row["status"])


def _after(row: dict[str, Any] | None, start: float | None) -> float | None:
    if row is None or start is None:
        return None
    return round(max(row["t_s"] - start, 0.0), 1)


def _a(value: Any) -> str:
    return f"{value:g}" if isinstance(value, int | float) else str(value)


def _line(rec: dict[str, Any]) -> str:
    """One short line for the answer and the notification."""
    s = rec.get("summary") or {}
    if rec["windows"].get("paused_at_s") is None:
        return "pause not sent"
    text = f"L0 {_a(rec.get('limit_before_a'))} A, X {_a(rec.get('x_a'))} A"
    if not rec.get("pause_ok"):
        text += ", pause FAILED"
    elif rec.get("resume_ok") is None:
        text += ", stopped before resume"
    elif not rec.get("resume_ok"):
        text += ", resume FAILED"
    else:
        x_ms = s.get("x_sent_ms_after_resume_call")
        text += f", X sent {x_ms} ms after resume" if rec.get("x_ok") else ", X call FAILED"
        seq = " > ".join(f"{_a(v)}@{t:.0f}s" for t, v in s.get("limit_after_resume_sequence", []))
        text += f"; limit {seq or '?'}"
        survived = s.get("x_survived")
        text += "; X survived: " + {True: "yes", False: "NO", None: "unknown"}[survived]
        if s.get("saw_32"):
            text += f", 32 @{s.get('saw_32_after_s')} s"
        if s.get("charging_back"):
            text += f"; charging @{s.get('charging_back_after_s')} s"
        elif s.get("charging_back") is False:
            text += "; NOT charging again"
    value = rec.get("restored_value_a")
    text += f"; back to {_a(value)} A " + ("ok" if rec.get("restored") is True else "FAILED")
    return text
