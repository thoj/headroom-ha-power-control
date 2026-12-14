"""Manual pause/resume test: what Easee reports after easee.action_command pause.

Runs only when its button is pressed, on the first watched charger that reports charging.
It sends "pause", records every status, power, current and reason-for-no-current change
for 90 s, sends "resume" and records 120 s more. Resume is always sent at the end (one
retry), and at once when the test is aborted (second press, unload, Home Assistant stop).
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections import deque
from typing import TYPE_CHECKING, Any

from homeassistant.components import persistent_notification
from homeassistant.core import Event, EventStateChangedData, callback
from homeassistant.helpers.event import async_track_state_change_event
from homeassistant.util import dt as dt_util

from .circuit import is_charging
from .const import DOMAIN, PAUSE_WATCH_S, POWER_BACK_KW, POWER_ZERO_KW, RESUME_WATCH_S
from .easee import EASEE_DOMAIN, SERVICE_ACTION_COMMAND, async_call_easee
from .timeline import UNUSABLE

if TYPE_CHECKING:
    from .probe import Charger, Probe

_LOGGER = logging.getLogger(__name__)

WATCHED_ROLES = ("status", "power", "current", "reason_no_current")
TESTS_KEPT = 10


def _num(value: Any) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


class _RefusedError(Exception):
    """The pause/resume test cannot start."""


class PauseTest:
    """Pause one charging charger, watch, resume, watch."""

    def __init__(self, probe: Probe) -> None:
        """Idle until the button is pressed. Results are kept in the timeline's store."""
        self.probe = probe
        self.task: asyncio.Task[None] | None = None
        self.charger: Charger | None = None
        self.record: dict[str, Any] | None = None
        self.refusals: deque[dict[str, Any]] = deque(maxlen=10)
        self.abort_reason: str | None = None
        self._abort = asyncio.Event()
        self._phase = "before"
        self._phase_t = 0.0
        self._last_attrs: dict[str, Any] = {}
        self._last_state: dict[str, str | None] = {}
        self._roles_by_entity: dict[str, str] = {}
        self.tests: list[dict[str, Any]] = []
        self.interrupted: dict[str, Any] | None = None
        self.running_info: dict[str, Any] | None = None
        probe.timeline.providers["pause_tests"] = lambda: self.tests
        probe.timeline.providers["pause_running"] = lambda: self.running_info

    @property
    def running(self) -> bool:
        """True while a test is running."""
        return self.task is not None and not self.task.done()

    def _notify(self, message: str) -> None:
        persistent_notification.async_create(
            self.probe.hass,
            message,
            title="Headroom probe: pause/resume test",
            notification_id=f"{DOMAIN}_pause",
        )

    @callback
    def restore(self) -> None:
        """After the timeline's store is loaded: take the finished tests, and say so if a
        test was cut off. Nothing is sent by itself."""
        self.tests = list(self.probe.timeline.loaded.get("pause_tests", []))[-TESTS_KEPT:]
        self.interrupted = self.probe.timeline.loaded.get("pause_running")
        if not (cut := self.interrupted):
            return
        _LOGGER.error(
            "A pause/resume test on %s started %s was cut off. The charger may still be "
            "paused: resume it in the Easee app",
            cut.get("charger"),
            cut.get("started"),
        )
        self._notify(
            f"A pause/resume test on {cut.get('charger')} started {cut.get('started')} was cut "
            "off before resume was confirmed. Check the charger in the Easee app."
        )

    # ------------------------------------------------------------------ control

    async def async_press(self) -> None:
        """Start a test, or abort the running one (which resumes at once)."""
        if self.running:
            self.abort("button pressed again")
            return
        try:
            charger = self._check_start()
        except _RefusedError as err:
            self.refusals.append(
                {"at": dt_util.now().isoformat(timespec="seconds"), "why": str(err)}
            )
            _LOGGER.warning("Pause/resume test refused: %s", err)
            self._notify(f"Refused: {err}")
            return
        self.charger = charger
        self.abort_reason = None
        self._abort = asyncio.Event()
        self.task = self.probe.hass.async_create_background_task(
            self._run(charger), f"{DOMAIN} pause/resume test"
        )

    @callback
    def abort(self, reason: str) -> None:
        """Stop at once. The runner then sends resume, if not sent yet."""
        if self.running and not self._abort.is_set():
            self.abort_reason = reason
            self._abort.set()
            _LOGGER.warning("Pause/resume test aborting: %s", reason)

    async def async_stop(self, reason: str) -> None:
        """Abort and wait until resume was sent (unload, Home Assistant stop)."""
        if self.task is None or self.task.done():
            return
        self.abort(reason)
        _done, pending = await asyncio.wait({self.task}, timeout=60)
        if pending:
            _LOGGER.error("Pause/resume test did not finish within 60 s")

    def _check_start(self) -> Charger:
        probe = self.probe
        hass = probe.hass
        if probe.split.running:
            raise _RefusedError("the circuit split test is running")
        if probe.phase.running:
            raise _RefusedError("the phase switch test is running")
        if probe.zero.running:
            raise _RefusedError("the 0 A limit test is running")
        if probe.resume.running:
            raise _RefusedError("the resume order test is running")
        if not hass.services.has_service(EASEE_DOMAIN, SERVICE_ACTION_COMMAND):
            raise _RefusedError("easee.action_command is not available")
        options = probe.action_command_options
        if options and not {"pause", "resume"} <= set(options):
            raise _RefusedError(f"easee.action_command does not list pause and resume: {options}")
        states = {}
        for charger in probe.chargers.values():
            state = charger.state(hass, "status")
            states[charger.label] = state.state if state else None
            if state is not None and is_charging(state.state):
                return charger
        raise _RefusedError(f"no watched charger reports charging ({states})")

    # ------------------------------------------------------------------ run

    async def _wait(self, seconds: float) -> bool:
        """Sleep, or return True at once when the test is aborted."""
        try:
            async with asyncio.timeout(seconds):
                await self._abort.wait()
        except TimeoutError:
            return False
        return True

    async def _command(self, charger: Charger, command: str, rec: dict[str, Any]) -> None:
        data = {"device_id": charger.device_id, SERVICE_ACTION_COMMAND: command}
        rec["sent_at"] = dt_util.now().isoformat(timespec="seconds")
        rec["data"] = data
        t0 = time.perf_counter()
        await async_call_easee(self.probe.hass, SERVICE_ACTION_COMMAND, data)
        rec["call_ms"] = round((time.perf_counter() - t0) * 1000, 1)
        _LOGGER.info("Pause/resume test: %s sent to %s", command, charger.label)

    async def _resume(self, charger: Charger, rec: dict[str, Any]) -> bool:
        for attempt in (1, 2):
            self._phase, self._phase_t = "resume", dt_util.utcnow().timestamp()
            try:
                await self._command(charger, "resume", rec["resume"])
            except Exception as err:  # retry once, then tell the user
                rec["resume"]["error"] = f"{type(err).__name__}: {err}"
                _LOGGER.error("Pause/resume test: resume failed (attempt %s): %s", attempt, err)
                if attempt == 1:
                    await asyncio.sleep(5)
            else:
                rec["resume"]["ok"] = True
                rec["resume"]["attempts"] = attempt
                return True
        rec["resume"]["ok"] = False
        return False

    @callback
    def _on_change(self, event: Event[EventStateChangedData]) -> None:
        if self.record is None:
            return
        entity_id, new = event.data["entity_id"], event.data["new_state"]
        role = self._roles_by_entity.get(entity_id, entity_id)
        value = new.state if new else None
        ev: dict[str, Any] = {
            "phase": self._phase,
            "after_s": round(event.time_fired_timestamp - self._phase_t, 1),
            "role": role,
            "state": value,
        }
        if role == "status" and new is not None:
            changed = {k: v for k, v in new.attributes.items() if self._last_attrs.get(k) != v}
            self._last_attrs = dict(new.attributes)
            if changed:
                ev["attributes_changed"] = changed
        elif value == self._last_state.get(role):
            return  # attribute-only change of power, current or reason
        self._last_state[role] = value
        self.record["events"].append(ev)

    async def _run(self, charger: Charger) -> None:
        hass = self.probe.hass
        before = {role: charger.state(hass, role) for role in WATCHED_ROLES}
        status = before["status"]
        rec: dict[str, Any] = {
            "started": dt_util.now().isoformat(timespec="seconds"),
            "charger": charger.label,
            "watch_s": {"after_pause": PAUSE_WATCH_S, "after_resume": RESUME_WATCH_S},
            "before": {role: s.state if s else None for role, s in before.items()},
            "status_attributes_before": dict(status.attributes) if status else None,
            "pause": {},
            "resume": {},
            "events": [],
            "result": None,
        }
        self.record = rec
        self._last_attrs = dict(status.attributes) if status else {}
        self._last_state = {role: s.state if s else None for role, s in before.items()}
        self._roles_by_entity = {
            charger.roles[role]: role for role in WATCHED_ROLES if role in charger.roles
        }
        self.running_info = {"started": rec["started"], "charger": charger.label}
        await self.probe.timeline.async_save()
        unsub = async_track_state_change_event(hass, list(self._roles_by_entity), self._on_change)
        self._notify(
            f"Pausing {charger.label}. Resume follows after {PAUSE_WATCH_S:.0f} s. "
            "Press the button again to resume at once."
        )
        resumed = False
        try:
            try:
                self._phase, self._phase_t = "pause", dt_util.utcnow().timestamp()
                await self._command(charger, "pause", rec["pause"])
                await self._wait(PAUSE_WATCH_S)
            finally:
                resumed = await self._resume(charger, rec)  # always, also on error or cancel
            if resumed and not self._abort.is_set():
                await self._wait(RESUME_WATCH_S)
            rec["result"] = f"aborted: {self.abort_reason}" if self._abort.is_set() else "done"
        except asyncio.CancelledError:
            rec["result"] = "cancelled (Home Assistant stopping)"
            raise
        except Exception as err:  # resume was sent above whatever went wrong
            rec["result"] = f"error: {type(err).__name__}: {err}"
            _LOGGER.exception("Pause/resume test failed")
        finally:
            unsub()
            rec["ended"] = dt_util.now().isoformat(timespec="seconds")
            rec["summary"] = self.summarise(rec)
            self.record = None
            if resumed:
                self.running_info = None
            self.tests = [*self.tests, rec][-TESTS_KEPT:]
            self.probe.timeline.schedule_save()
            self._report(rec, resumed)

    # ------------------------------------------------------------------ results

    @staticmethod
    def summarise(rec: dict[str, Any]) -> dict[str, Any]:
        """Status sequences with delays, and when power reached zero and came back."""
        out: dict[str, Any] = {}
        for phase in ("pause", "resume"):
            events = [e for e in rec["events"] if e["phase"] == phase]
            statuses = [[e["after_s"], e["state"]] for e in events if e["role"] == "status"]
            reasons = [
                [e["after_s"], e["state"]] for e in events if e["role"] == "reason_no_current"
            ]
            power = [(e["after_s"], _num(e["state"])) for e in events if e["role"] == "power"]
            if phase == "pause":
                first = next((s for s in statuses if s[1] not in UNUSABLE), None)
                hit = next((t for t, p in power if p is not None and p <= POWER_ZERO_KW), None)
                key = "power_zero_after_s"
            else:
                first = next((s for s in statuses if is_charging(s[1])), None)
                hit = next((t for t, p in power if p is not None and p > POWER_BACK_KW), None)
                key = "power_back_after_s"
            out[phase] = {
                "status_sequence": statuses,
                "first_status": first,
                key: hit,
                "power_sequence": [[t, p] for t, p in power],
                "reason_sequence": reasons,
            }
        return out

    def _report(self, rec: dict[str, Any], resumed: bool) -> None:
        s = rec["summary"]
        text = (
            f"Result: {rec['result']}.\n"
            f"After pause: status {s['pause']['status_sequence']}, power zero after "
            f"{s['pause']['power_zero_after_s']} s.\n"
            f"After resume: status {s['resume']['status_sequence']}, power back after "
            f"{s['resume']['power_back_after_s']} s."
        )
        if not resumed:
            text = f"**Resume failed: resume {rec['charger']} in the Easee app.**\n" + text
            _LOGGER.error("Pause/resume test could not resume %s: %s", rec["charger"], rec)
        else:
            _LOGGER.warning("Pause/resume test finished: %s", rec)
        self._notify(text)

    def details(self) -> dict[str, Any]:
        """Running test, refusals and finished tests."""
        return {
            "interrupted_before_last_start": self.interrupted,
            "running": self.record,
            "refusals": list(self.refusals),
            "finished": self.tests,
        }

    def answer(self) -> str:
        """Short answer from the last test."""
        if self.record is not None:
            return f"running on {self.record['charger']}, phase {self._phase}"
        if not self.tests:
            return "Not run yet: press Run pause/resume test while a car charges"
        last = self.tests[-1]
        s = last["summary"]

        def seq(phase: str) -> str:
            return " > ".join(f"{v}@{t:.0f}s" for t, v in s[phase]["status_sequence"]) or "none"

        return (
            f"{last['charger']} {last['result'][:20]}; after pause: {seq('pause')}, power 0 "
            f"after {s['pause']['power_zero_after_s']} s; after resume: {seq('resume')}, power "
            f"back after {s['resume']['power_back_after_s']} s"
        )
