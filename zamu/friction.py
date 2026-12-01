"""Weekly friction reconstructed from plan event logs."""

from __future__ import annotations

import datetime as dt
from collections import defaultdict

from . import store

KEYS = ("adopted", "revived", "admission_holds", "admission_hours", "budget_holds",
        "budget_hours", "admit_holds", "admit_hours", "nagged_waits", "pm_reports",
        "verify_reopens", "waited_items", "wait_hours", "wait_hours_per_item")
WAIT_STATES = ("waiting", "stuck")


def _ends_wait(ev: dict) -> bool:
    """A worker's wait ends when it reports progress or its item settles, not when it parks."""
    what = ev.get("what")
    return (what == "report" and ev.get("state") in ("running", "review", "done") or
            what == "mark" or what == "oracle" and ev.get("ok") is True)


def _at(raw: str) -> dt.datetime | None:
    try:
        return dt.datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except (ValueError, TypeError, AttributeError):
        return None


def _advances_item(ev: dict) -> bool:
    """A ready item's next state change ends any unresolved launch hold."""
    what = ev.get("what")
    return (what in ("adopt", "assign", "launch", "relaunch", "mark") or
            what == "report" and ev.get("state") in ("running", "review", "done") or
            what == "oracle" and ev.get("ok") is True or
            what == "verify" and ev.get("ok") is True)


def totals(plan_dirs: list, now: dt.datetime) -> dict:
    week = (now - dt.timedelta(days=now.weekday())).replace(hour=0, minute=0, second=0, microsecond=0)
    previous = week - dt.timedelta(days=7)
    end = week + dt.timedelta(days=7)
    buckets = {"this_week": defaultdict(float), "previous_week": defaultdict(float)}
    unknown = False
    for d in plan_dirs:
        try:
            events = store.events(d)
        except (store.StoreError, OSError):
            unknown = True
            continue
        dead = set()
        holds = {}
        waits: dict[str, dt.datetime] = {}
        for ev in events:
            at = _at(ev.get("t"))
            if at is None or at > now:
                continue
            item = ev.get("item", "")
            if item and _ends_wait(ev) and item in waits:
                _wait(buckets, item, waits.pop(item), at, previous, week, end, plan=str(d))
            elif item and item not in waits:
                if ev.get("what") == "report" and ev.get("state") in WAIT_STATES:
                    waits[item] = at
                elif ev.get("what") == "wait_round":
                    # A quiet wait is only known at its first round, but began at `since`.
                    waits[item] = min(_at(ev.get("since")) or at, at)
            bucket = "this_week" if week <= at < end else "previous_week" if previous <= at < week else None
            what, item = ev.get("what"), ev.get("item", "")
            if item and _advances_item(ev):
                for key in [key for key in holds if key[0] == item]:
                    _hours(buckets, key[1] + "_hours", holds.pop(key), at, previous, week, end)
            if what == "worker":
                if ev.get("worker") == "dead":
                    dead.add(item)
                elif ev.get("worker") == "live" and item in dead:
                    if bucket:
                        buckets[bucket]["revived"] += 1
                    dead.discard(item)
            if what == "launch_hold":
                reason = ev.get("reason")
                if reason not in ("admission", "budget", "admit"):
                    continue
                key = (item, reason)
                if ev.get("state") == "start":
                    if key not in holds:
                        holds[key] = at
                        if bucket:
                            buckets[bucket][reason + "_holds"] += 1
                elif ev.get("state") == "end" and key in holds:
                    _hours(buckets, reason + "_hours", holds.pop(key), at, previous, week, end)
            if not bucket:
                continue
            if what == "adopt":
                buckets[bucket]["adopted"] += 1
            elif what == "wait_nag":
                buckets[bucket]["nagged_waits"] += 1
            elif what == "report" and ev.get("from_pm") is True:
                buckets[bucket]["pm_reports"] += 1
            elif what == "verify" and ev.get("ok") is False:
                buckets[bucket]["verify_reopens"] += 1
        for (_item, reason), start in holds.items():
            _hours(buckets, reason + "_hours", start, now, previous, week, end)
        for item, start in waits.items():
            _wait(buckets, item, start, now, previous, week, end, plan=str(d))
    for values in buckets.values():
        items = values.pop("_waited", set())
        values["waited_items"] = len(items)
        values["wait_hours_per_item"] = values["wait_hours"] / len(items) if items else 0.0
    return {**{key: {name: round(values[name], 1) if "_hours" in name else int(values[name])
                    for name in KEYS} for key, values in buckets.items()}, "unknown": unknown}


def _hours(buckets, name, start, stop, previous, week, end):
    for label, lo, hi in (("previous_week", previous, week), ("this_week", week, min(end, stop))):
        seconds = (min(stop, hi) - max(start, lo)).total_seconds()
        if seconds > 0:
            buckets[label][name] += seconds / 3600


def _wait(buckets, item, start, stop, previous, week, end, plan=""):
    """Wait-hours, split across the weeks they fall in; an item counts in each week it waited."""
    _hours(buckets, "wait_hours", start, stop, previous, week, end)
    for label, lo, hi in (("previous_week", previous, week), ("this_week", week, end)):
        if start < hi and stop > lo:
            buckets[label].setdefault("_waited", set()).add((plan, item))
