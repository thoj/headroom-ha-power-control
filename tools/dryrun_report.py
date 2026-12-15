"""Compare a week of Headroom in dry run with what the house did (Implementation.md, step 5).

Reads, through Home Assistant's REST API: Headroom's diagnostics (settings, its own entity
ids, the chargers' power entities), and the recorder history of the meter, the chargers and
Headroom's entities. Writes one row per clock hour: the import, Headroom's own figure for the
hour, the budget, what the chargers drew, how long Headroom was limiting or shedding, and the
actions it logged, sent or not. Then every action, hour by hour.

    HA_TOKEN=... python tools/dryrun_report.py --url http://homeassistant.local:8123 --days 7

The token is a long-lived access token (your profile, Security). It is read from HA_TOKEN only,
so it stays out of the shell history. The recorder keeps 10 days by default.
"""

from __future__ import annotations

import argparse
import os
import sys
from collections import Counter, defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

UNUSABLE = {"unknown", "unavailable", "", None}
NONE = "\u2013"  # An en dash for a missing figure.
HOLD = timedelta(minutes=15)  # A power value counts this long without a new one.
HOUR = timedelta(hours=1)
RESET_GRACE = timedelta(minutes=5)  # How late a meter may reset its hour counter.
Series = list[tuple[datetime, float | None]]


# ---------------------------------------------------------------- pure part (tested)


def parse_series(states: Iterable[dict[str, Any]], scale: float = 1.0) -> Series:
    """History states to (time, value) pairs; unusable states give None (a gap)."""
    series: Series = []
    for item in states:
        at = datetime.fromisoformat(item.get("last_changed") or item["last_updated"])
        raw = item.get("state")
        try:
            value = None if raw is None or raw in UNUSABLE else float(raw) * scale
        except (TypeError, ValueError):
            value = None
        series.append((at, value))
    return series


def power_scale(states: Sequence[dict[str, Any]]) -> float:
    """Factor from the entity's unit to W (the first state carries the attributes)."""
    unit = states[0].get("attributes", {}).get("unit_of_measurement") if states else None
    return 1000.0 if str(unit).lower() == "kw" else 1.0


def hours(start: datetime, end: datetime, tz: ZoneInfo) -> list[datetime]:
    """Local clock hours that start inside [start, end)."""
    first = start.astimezone(tz).replace(minute=0, second=0, microsecond=0)
    if first < start:
        first += HOUR
    found = []
    at = first
    while at < end:
        found.append(at)
        at = (at.astimezone(ZoneInfo("UTC")) + HOUR).astimezone(tz)  # DST safe
    return found


def energy_kwh(series: Series, start: datetime, end: datetime) -> float | None:
    """Energy in [start, end) from power in W, holding each value up to HOLD.

    None when no usable value covers any of the span.
    """
    total = 0.0
    covered = False
    for i, (at, watts) in enumerate(series):
        upto = series[i + 1][0] if i + 1 < len(series) else end
        upto = min(upto, at + HOLD)
        lo, hi = max(at, start), min(upto, end)
        if watts is None or hi <= lo:
            continue
        covered = True
        total += watts * (hi - lo).total_seconds() / 3_600_000
    return total if covered else None


def last_before(series: Series, end: datetime, start: datetime | None = None) -> float | None:
    """The last usable value before ``end`` (and at or after ``start``, if given)."""
    found = None
    for at, value in series:
        if at >= end:
            break
        if value is not None and (start is None or at >= start):
            found = value
    return found


def hour_counter_total(series: Series, start: datetime, end: datetime) -> float | None:
    """The meter's own count for the clock hour [start, end): the top of its run between resets.

    The reader resets its hour counter late (about 42 s after the hour on the real home), so
    the hour's first seconds still show the previous hour's total, and its last value comes
    just after the hour ends. The run between two resets that has the most values inside the
    hour is this hour's, and its highest value is the hour's total.
    """
    runs: list[list[tuple[datetime, float]]] = []
    for at, value in series:
        if value is None or not start - RESET_GRACE <= at < end + RESET_GRACE:
            continue
        if not runs or value < runs[-1][-1][1]:
            runs.append([])
        runs[-1].append((at, value))
    inside = [(sum(start <= at < end for at, _ in run), run) for run in runs]
    best = max(inside, key=lambda item: item[0], default=(0, []))
    return max(v for _, v in best[1]) if best[0] else None


def state_seconds(states: Iterable[dict[str, Any]], start: datetime, end: datetime) -> Counter[str]:
    """Seconds spent in each state of a text sensor within [start, end)."""
    items = [
        (datetime.fromisoformat(s.get("last_changed") or s["last_updated"]), str(s.get("state")))
        for s in states
    ]
    spent: Counter[str] = Counter()
    for i, (at, state) in enumerate(items):
        upto = items[i + 1][0] if i + 1 < len(items) else end
        lo, hi = max(at, start), min(upto, end)
        if hi > lo:
            spent[state] += int((hi - lo).total_seconds())
    return spent


def actions(states: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    """Every logged action, once, oldest first, from the last action sensor's history.

    Each state carries the last ten log entries in its attributes, so entries repeat.
    """
    seen: dict[tuple[str, str], dict[str, Any]] = {}
    for state in states:
        for entry in state.get("attributes", {}).get("log", []) or []:
            seen.setdefault((entry["at"], entry["reason"]), entry)
    return sorted(seen.values(), key=lambda e: e["at"])


@dataclass
class HourRow:
    start: datetime
    import_kwh: float | None
    meter_hour_kwh: float | None
    headroom_kwh: float | None
    budget_kwh: float | None
    charger_kwh: dict[str, float | None]
    status: Counter[str]
    actions: list[dict[str, Any]] = field(default_factory=list)

    @property
    def measured_kwh(self) -> float | None:
        """The meter's own hour counter when there is one, else the integrated power."""
        return self.meter_hour_kwh if self.meter_hour_kwh is not None else self.import_kwh

    @property
    def over(self) -> bool:
        m, b = self.measured_kwh, self.budget_kwh
        return m is not None and b is not None and m > b


@dataclass
class History:
    """What the report needs, already fetched."""

    tz: ZoneInfo
    start: datetime
    end: datetime
    dry_run: bool
    meter: Series
    meter_hour: Series
    headroom_hour: Series
    budget: Series
    chargers: dict[str, Series]
    status: list[dict[str, Any]]
    last_action: list[dict[str, Any]]


def rows(history: History) -> list[HourRow]:
    log = actions(history.last_action)
    by_hour: dict[datetime, list[dict[str, Any]]] = defaultdict(list)
    for entry in log:
        at = datetime.fromisoformat(entry["at"]).astimezone(history.tz)
        by_hour[at.replace(minute=0, second=0, microsecond=0)].append(entry)
    result = []
    for start in hours(history.start, history.end, history.tz):
        end = (start.astimezone(ZoneInfo("UTC")) + HOUR).astimezone(history.tz)
        result.append(
            HourRow(
                start=start,
                import_kwh=energy_kwh(history.meter, start, end),
                meter_hour_kwh=hour_counter_total(history.meter_hour, start, end),
                headroom_kwh=last_before(history.headroom_hour, end, start),
                budget_kwh=last_before(history.budget, end),
                charger_kwh={
                    name: energy_kwh(s, start, end) for name, s in history.chargers.items()
                },
                status=state_seconds(history.status, start, end),
                actions=by_hour.get(start, []),
            )
        )
    return result


def _kwh(value: float | None) -> str:
    return NONE if value is None else f"{value:.2f}"


def _status(spent: Counter[str]) -> str:
    busy = {k: v for k, v in spent.items() if k in ("limiting", "shedding", "over_budget")}
    return ", ".join(f"{k} {v // 60} min" for k, v in sorted(busy.items())) or ""


def report(history: History) -> str:
    table = rows(history)
    known = [r for r in table if r.measured_kwh is not None]
    over = [r for r in table if r.over]
    acted = [r for r in table if r.actions]
    diffs = [
        abs(r.headroom_kwh - r.measured_kwh)
        for r in table
        if r.headroom_kwh is not None and r.measured_kwh is not None
    ]
    highest = max(known, key=lambda r: r.measured_kwh or 0.0, default=None)
    reasons = Counter(e["reason"].split(":")[0] for r in table for e in r.actions)
    fmt = "%Y-%m-%d %H:%M"
    lines = [
        "# Headroom dry-run report",
        "",
        f"{history.start.astimezone(history.tz):{fmt}} to "
        f"{history.end.astimezone(history.tz):{fmt}} ({history.tz.key}). "
        f"Dry run is {'on' if history.dry_run else 'OFF'}.",
        "",
        "## Summary",
        "",
        f"- Hours with a meter figure: {len(known)} of {len(table)}.",
        f"- Hours over the budget: {len(over)}"
        + (f" ({', '.join(r.start.strftime('%a %H:00') for r in over[:12])})" if over else "")
        + ".",
        f"- Over the budget with an action logged that hour: "
        f"{sum(1 for r in over if r.actions)} of {len(over)}.",
        f"- Hours where Headroom logged an action: {len(acted)}.",
        "- Highest hour: "
        + (
            f"{_kwh(highest.measured_kwh)} kWh, {highest.start.strftime('%a %d %H:00')}."
            if highest
            else f"{NONE}."
        ),
        "- Headroom's own figure for the hour against the meter: "
        + (
            f"off by {sum(diffs) / len(diffs):.2f} kWh on average, {max(diffs):.2f} at most."
            if diffs
            else "no hours to compare."
        ),
    ]
    if reasons:
        lines += ["", "Actions by kind:", ""]
        lines += [f"- {kind}: {n}" for kind, n in reasons.most_common()]
    names = sorted(history.chargers)
    lines += [
        "",
        "## Hours",
        "",
        "Measured is the meter's own hour counter when there is one, else the import power "
        "added up. Headroom is its own figure for the hour at the hour's end.",
        "",
        "| Hour | Measured kWh | Headroom kWh | Budget kWh | Over | "
        + "".join(f"{n} kWh | " for n in names)
        + "Limiting or shedding | Actions |",
        "| --- | ---: | ---: | ---: | --- | " + "---: | " * len(names) + "--- | ---: |",
    ]
    for r in table:
        lines.append(
            f"| {r.start.strftime('%a %d %H:00')} | {_kwh(r.measured_kwh)} | "
            f"{_kwh(r.headroom_kwh)} | {_kwh(r.budget_kwh)} | {'**over**' if r.over else ''} | "
            + "".join(f"{_kwh(r.charger_kwh[n])} | " for n in names)
            + f"{_status(r.status)} | {len(r.actions) or ''} |"
        )
    lines += ["", "## Actions", ""]
    for r in acted:
        lines.append(f"### {r.start.strftime('%a %d %H:00')}")
        lines.append("")
        for e in r.actions:
            at = datetime.fromisoformat(e["at"]).astimezone(history.tz)
            sent = "sent" if e.get("sent") else "not sent"
            error = f", failed: {e['error']}" if e.get("error") else ""
            lines.append(f"- {at:%H:%M:%S} {e['reason']} ({sent}{error})")
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


# ---------------------------------------------------------------- Home Assistant


class Client:
    def __init__(self, url: str, token: str) -> None:
        import requests  # noqa: PLC0415 - only the fetching part needs it

        self.url = url.rstrip("/")
        self.session = requests.Session()
        self.session.headers["Authorization"] = f"Bearer {token}"

    def get(self, path: str, **params: str) -> Any:
        response = self.session.get(f"{self.url}{path}", params=params, timeout=120)
        response.raise_for_status()
        return response.json()

    def history(
        self, ids: Sequence[str], start: datetime, end: datetime, attributes: bool = False
    ) -> dict[str, list[dict[str, Any]]]:
        params = {
            "end_time": end.isoformat(),
            "filter_entity_id": ",".join(ids),
            "significant_changes_only": "0",
        }
        if not attributes:
            params["minimal_response"] = ""
        found = self.get(f"/api/history/period/{start.isoformat()}", **params)
        result: dict[str, list[dict[str, Any]]] = {}
        for states in found:
            if states:
                result[states[0]["entity_id"]] = states
        return result


def fetch(client: Client, start: datetime, end: datetime) -> History:
    tz = ZoneInfo(client.get("/api/config")["time_zone"])
    entries = client.get("/api/config/config_entries/entry", domain="headroom")
    if not entries:
        raise SystemExit("Headroom is not set up on this Home Assistant.")
    data = client.get(f"/api/diagnostics/config_entry/{entries[0]['entry_id']}")["data"]
    settings, home = data["settings"], data["entities"]["home"]
    meter, meter_hour = settings["power_entity"], settings.get("hour_import_entity")
    chargers = {name: c["power_entity"] for name, c in data["chargers"].items()}
    numeric = [meter, home["energy_this_hour"], home["effective_hour_budget"], *chargers.values()]
    if meter_hour:
        numeric.append(meter_hour)
    plain = client.history([*numeric, home["status"]], start, end)
    with_log = client.history([home["last_action"]], start, end, attributes=True)

    def series(entity: str | None, power: bool = False) -> Series:
        states = plain.get(entity or "", [])
        return parse_series(states, power_scale(states) if power else 1.0)

    return History(
        tz=tz,
        start=start,
        end=end,
        dry_run=bool(data.get("dry_run")),
        meter=series(meter, power=True),
        meter_hour=series(meter_hour),
        headroom_hour=series(home["energy_this_hour"]),
        budget=series(home["effective_hour_budget"]),
        chargers={name: series(e, power=True) for name, e in chargers.items()},
        status=plain.get(home["status"], []),
        last_action=with_log.get(home["last_action"], []),
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--url", required=True, help="Home Assistant, e.g. http://homeassistant.local:8123"
    )
    parser.add_argument("--days", type=float, default=7.0, help="how far back (default 7)")
    parser.add_argument("--out", type=Path, help="write the report here instead of printing it")
    args = parser.parse_args(argv)
    token = os.environ.get("HA_TOKEN")
    if not token:
        parser.error("set HA_TOKEN to a long-lived access token")
    end = datetime.now(ZoneInfo("UTC")).replace(minute=0, second=0, microsecond=0)
    text = report(fetch(Client(args.url, token), end - timedelta(days=args.days), end))
    if args.out:
        args.out.write_text(text, encoding="utf-8")
    else:
        sys.stdout.write(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
