"""`zamu watch`: the mechanical loop, run by a process, so no PM has to be prodded.

Launching is mechanical. Once the user has approved a plan's dry run, "a slot is free and
item X is ready, so start it" needs no judgement, and it must not wait for a model to wake up.
Waiting inside a process costs nothing; waiting inside a model turn costs tokens, which is what
made a polling PM inefficient (Daniel, 2026-10-12: "A foreman that I have to prod to do
something isn't very helpful").

So the watcher does the mechanical part and the PM does the judgement. Each all-plan tick:

- `pulse`, with oracles and pins only every `oracle_interval`, since they can call `gh` or git;
- allocate free slots across autolaunch plans, serving reserves and priorities first;
- turn the board's attention lines into stable keys, and message the PM through session-coord
  only about what is new since the last message: launches, items that changed state, and new
  attention. Busy admission and unknown budgets have episode keys that clear when the
  condition clears; the latest readings stay visible on the board.

Run it as a systemd user service (`zamu service install`), one watcher for the whole box, or
from a PM session as a background task with `--exit-on-news`, in which case it prints the news
and exits, and the harness wakes the PM.

This reverses the original "no daemon" decision, recorded in DESIGN.md: the reason given then,
that a daemon needs keeping alive across reboots, is what systemd provides.
"""

from __future__ import annotations

import datetime as dt
import copy
import fcntl
import os
import re
import shutil
import signal
import tempfile
import time
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Callable

from . import config, engine, graph, plan_admit, render, store
from .launch import LaunchError
from .plan import PlanError, load

DIGITS = re.compile(r"\d+")
PR_TAIL = re.compile(r"; (worker told|tell [^;]*|`zamu prs --ack [^`]*` once handled)$")
BUSY_LINE = "launches wait, the box is busy: "


def key(line: str) -> str:
    """Stable attention identity despite changing queue members, ages, or pane quotes."""
    if line.startswith("merges queue in "):
        return line.partition(": ")[0]
    if PR_TAIL.search(line):
        # Who has been told changes as delivery happens; the news itself is the identity, and
        # its PR number is part of it, so digits stay.
        return PR_TAIL.sub("", line)
    if ": trust dialog in pane " in line:
        return line  # a new pane is a new launch and needs its own notice
    if ": pane quiet " in line:
        line = line.split("; last visible: ", 1)[0]
    return DIGITS.sub("#", line)


def _attention_key(line: str, doc: dict[str, Any], seen: set[str]) -> str:
    """Keep an unreadable trust pane in the same idle episode as its known dialog."""
    iid, sep, _ = line.partition(": pane quiet ")
    if not sep:
        iid, sep, _ = line.partition(": no report for ")
    if sep:
        rec = doc.get("items", {}).get(iid, {})
        if rec.get("trust_dialog") and rec.get("pane"):
            trust = _trust_key(iid, rec["pane"])
            if trust in seen:
                return trust
    return key(line)


def _trust_key(iid: str, pane: str) -> str:
    return key(f"{iid}: trust dialog in pane {pane}; "
               "Claude Code is waiting for folder trust")


def _report_wait(line: str, doc: dict[str, Any]) -> bool:
    """The report notice has already delivered this waiting line to the PM."""
    iid, sep, rest = line.partition(": waiting on ")
    return bool(sep and rest and doc.get("items", {}).get(iid, {}).get("waiting"))


def _plan_allows_launch(plan, doc: dict[str, Any]) -> bool:
    if not plan.autolaunch:
        return False
    if not plan.admit:
        return True
    reading = plan_admit.for_plan(plan.admit, doc.get("admit"))
    return reading is not None and not plan_admit.held(reading)


def _launch_choices(plan, doc: dict[str, Any], cfg: config.Config,
                    readings: dict) -> list[tuple[str, str]]:
    """Ready items with a free slot and an engine that would launch without box pressure."""
    if not _plan_allows_launch(plan, doc):
        return []
    used, cap = engine.slots(plan, doc, cfg)
    if used >= cap:
        return []
    load = engine.engine_load(plan, doc)
    choices = []
    for iid in graph.launchable(plan, graph.states(plan, doc)):
        selected, _ = engine._choose(plan.items[iid], cfg, load, readings)
        if selected:
            try:
                cfg.model_for(selected, plan.items[iid].tier, plan.items[iid].model)
            except config.ConfigError:
                continue
            choices.append((iid, selected))
    return choices


@dataclass
class Tick:
    plan: str
    launched: list[str] = field(default_factory=list)
    changes: list[str] = field(default_factory=list)
    #: PM dependency lines with (rendered line, source key, content-aware snapshot id).
    dep_notices: list[tuple[str, str, str]] = field(default_factory=list)
    attention: list[str] = field(default_factory=list)   # new since the last message
    errors: list[str] = field(default_factory=list)
    #: Wait rounds: a worker each, its line and pane tail, already rationed by backoff.
    rounds: list[str] = field(default_factory=list)
    budget_readings: dict = field(default_factory=dict)
    prelaunch_choices: list[tuple[str, str]] = field(default_factory=list)
    ready_holds: dict[str, str] = field(default_factory=dict)
    pass_holds: dict[str, str] = field(default_factory=dict)
    pass_engines: set[str] = field(default_factory=set)
    plan_changed: bool = False
    skipped: bool = False

    @property
    def news(self) -> bool:
        return bool(self.launched or self.changes or self.attention or self.errors
                    or self.rounds)

    def digest(self) -> str:
        parts = []
        if self.launched:
            parts.append("launched " + ", ".join(self.launched))
        if self.changes:
            parts.append("; ".join(self.changes))
        if self.attention:
            parts.append("needs you: " + "; ".join(self.attention))
        if self.errors:
            parts.append("errors: " + "; ".join(self.errors))
        text = (f"zamu watch, plan {self.plan}: " + (". ".join(parts) + ". " if parts else "")
                + f"Run `zamu board --plan {self.plan}`.")
        if self.rounds:
            text += ("\nrounds:\n" + "\n".join(self.rounds)
                     + "\nClear each from the plan's rules, pm.md or the brief, a peer, or an "
                       "easy-to-reverse decision of your own; ask Daniel only after those.")
        return text


def world_for(doc: dict[str, Any], cfg: config.Config,
              base: Callable[[], engine.World]) -> engine.World:
    """The watcher has no project and no tmux session of its own: it borrows the PM's."""
    w = base()
    pm = doc.get("pm", {})
    w.cwd = lambda: pm.get("repo", "")
    sess = cfg.tmux_session or pm.get("tmux_session", "")
    w.tmux_session = lambda: sess
    return w


def _notify_plan_change(t: Tick, plan_dir: Path, w: engine.World) -> None:
    if not t.attention:
        return
    pm = store.read(plan_dir).get("pm", {})
    if not pm.get("repo") or not pm.get("target") or pm.get("status") == "dead":
        return
    ok, why = w.coord.msg(pm["repo"], pm["target"], t.digest())
    if not ok:
        t.errors.append(f"could not message the PM: {why}")


def tick(plan_dir: Path, cfg: config.Config, base_world: Callable[[], engine.World],
         oracles_due: bool, notify: bool = True, *, launch: bool = True,
         finish: bool = True) -> Tick:
    try:
        plan = load(plan_dir / "plan.toml", name=plan_dir.name)
    except PlanError as e:
        t = Tick(plan_dir.name)
        t.errors.append(f"plan does not load: {e}")
        return t
    t = Tick(plan.name)
    snap = store.read(plan_dir)
    if (not oracles_due and plan.source_hash is not None and
            snap.get("watch", {}).get("last_plan_hash") == plan.source_hash and
            _dormant(plan, snap)):
        t.skipped = True
        return t
    w = world_for(snap, cfg, base_world)
    pulsed = engine.pulse(plan, plan_dir, cfg, w, oracles_due=oracles_due,
                          notify_parks=False, notify_reports=False)
    if pulsed.get("plan_changed"):
        t.plan_changed = True
        with store.transaction(plan_dir) as doc:
            watch_state = doc.setdefault("watch", {})
            count = watch_state.get("plan_change_aborts", 0) + 1
            watch_state["plan_change_aborts"] = count
            page = count >= 3 and not watch_state.get("plan_change_page_attempted")
            if page:
                watch_state["plan_change_page_attempted"] = True
        log(f"plan {plan.name}: watch pass discarded because plan.toml changed or became unreadable ({count} consecutive)")
        if page:
            t.attention.append(f"plan {plan.name}: plan.toml changed or was unreadable during {count} consecutive watch passes; inspect the file and its editors")
            if notify and finish:
                _notify_plan_change(t, plan_dir, w)
        return t
    with store.transaction(plan_dir) as doc:
        doc.get("watch", {}).pop("plan_change_aborts", None)
        doc.get("watch", {}).pop("plan_change_page_attempted", None)
        if plan.source_hash is not None:
            doc.setdefault("watch", {})["last_plan_hash"] = plan.source_hash
    t.changes += pulsed["changes"]
    t.rounds += pulsed.get("rounds", [])
    t.budget_readings = pulsed.get("budget_readings", {})
    t.prelaunch_choices = _launch_choices(plan, store.read(plan_dir), cfg, t.budget_readings)
    if oracles_due:
        # On the oracle cadence: a dozen local git reads, no fetch. CLI-only changes are logged
        # by dep_pass but do not wake the PM.
        try:
            t.changes += engine.dep_pass(plan, plan_dir, w, pm_notices=t.dep_notices)[0]
        except (store.StoreError, OSError) as e:
            t.errors.append(f"could not check tool versions: {e}")

    # The plan's own admit hook is asked once, and only when something could start; while it
    # holds, no path below would get past commit_launch, so none is tried.
    if launch and plan.autolaunch and not engine.admit_holds(plan, plan_dir, w):
        for iid in engine.ready_to_resume(plan, plan_dir, cfg, w):
            try:
                (ln,) = engine.prepare(plan, plan_dir, cfg, w, [iid], parked=True)
                got = engine.commit_launch(plan, plan_dir, cfg, w, ln)
                t.launched.append(f"{iid} resumed (pane {got.get('pane', '?')})")
            except engine.BusyError:
                pass
            except (config.ConfigError, engine.EngineError, LaunchError, OSError) as e:
                t.errors.append(f"could not resume {iid}: {e}")
        used, cap = engine.slots(plan, store.read(plan_dir), cfg)
        free = max(cap - used, 0)
        # Try every candidate until the free slots are used, so one that is always busy (its
        # engine's budget, say) does not stand in front of the rest.
        for iid, news in engine.revive_for_prs(plan, plan_dir).items():
            if free <= 0:
                break
            try:
                got = engine.revive(plan, plan_dir, cfg, w, iid, news)
                free -= 1
                t.launched.append(f"{iid} restarted for its PR (pane {got.get('pane', '?')})")
            except engine.BusyError:
                pass
            except (config.ConfigError, engine.EngineError, LaunchError, OSError) as e:
                t.errors.append(f"could not restart {iid} for its PR: {e}")
        for iid in engine.ready_to_fill(plan, plan_dir, cfg, w):
            try:
                (ln,) = engine.prepare(plan, plan_dir, cfg, w, [iid])
                got = engine.commit_launch(plan, plan_dir, cfg, w, ln)
                t.launched.append(f"{iid} (pane {got.get('pane', '?')})")
                if ln.engine in cfg.budgets:
                    t.pass_engines.add(ln.engine)
            except engine.BusyError as e:
                t.pass_holds[iid] = str(e)  # a later reading refused; retry next tick
            except (config.ConfigError, engine.EngineError, LaunchError, OSError) as e:
                t.errors.append(f"could not launch {iid}: {e}")

    if launch and plan.autolaunch:
        t.ready_holds = _ready_holds(plan, plan_dir, cfg, t,
                                     admission_checked=bool(cfg.admission and w.box_admission
                                                            and w.box_admission[0] is True
                                                            and t.launched),
                                     launched_engines=t.pass_engines,
                                     box_reading=w.box_admission,
                                     box_refusal=next((why for why in t.pass_holds.values()
                                                       if why.startswith("the box is busy")), ""))
    if finish:
        finish_tick(t, plan, plan_dir, cfg, w, notify)
    return t


def _dormant(plan, doc: dict[str, Any]) -> bool:
    """No worker or ready launch needs a quiet pass; oracle cadence still checks the plan."""
    if doc.get("admit") or doc.get("watch", {}).get("busy_notified_at"):
        # A timed admit hold must be rechecked, and a busy episode must be cleared before
        # its next ready item can page again.
        return False
    if any(w.get("worker") not in ("dead", "retired") for w in
           doc.get("workers", {}).values()):
        return False
    sts = graph.states(plan, doc)
    if any(st in graph.PARKED for st in sts.values()):
        return False
    if any(sts.get(iid) in graph.ACTIVE and
           any(doc.get("items", {}).get(iid, {}).get(k) for k in
               ("session", "pane", "worktree", "wid")) for iid in plan.items):
        return False
    return not (plan.autolaunch and graph.launchable(plan, sts))


def finish_tick(t: Tick, plan, plan_dir: Path, cfg: config.Config,
                w: engine.World, notify: bool, *, busy_page_allowed: bool = True) -> None:

    # The PM's own liveness is useful state, but telling that PM it is alive wakes it for no work.
    t.changes += [change for change in engine.check_pm(plan, plan_dir, cfg, w)
                  if change != "PM seen alive"]

    try:
        engine.recheck_expired_hold(plan, plan_dir, w)
    except (store.StoreError, OSError) as e:
        t.errors.append(f"could not ask the admit hook again: {e}")
    with store.transaction(plan_dir) as doc:
        now = w.now()
        lines = render.summary(plan, doc, cfg, now)["attention"]
        watch_state = doc.setdefault("watch", {})
        seen = set(watch_state.get("notified", []))
        current = {_attention_key(a, doc, seen): a for a in lines
                   if not a.startswith(BUSY_LINE) and " budget unknown: " not in a
                   and not _report_wait(a, doc)
                   and not a.startswith("budget escalation failed:")
                   and "waits for engine budget:" not in a}
        for iid, rec in doc.get("items", {}).items():
            if rec.get("trust_dialog") and rec.get("pane"):
                trust = _trust_key(iid, rec["pane"])
                if trust in seen and trust not in current:
                    current[trust] = ""  # no new line this tick, but the same prompt may return
        queues = graph.contention(plan, graph.states(plan, doc))
        old_members = watch_state.get("merge_members", {})
        t.attention = []
        for k, a in current.items():
            if k.startswith("merges queue in "):
                repo = k.removeprefix("merges queue in ")
                gained = set(queues[repo]) - set(old_members.get(repo, []))
                # A pre-upgrade watcher may have recorded the old full-line key.
                if gained and DIGITS.sub("#", a) not in seen:
                    t.attention.append(a)
            elif k not in seen and a not in t.changes:
                t.attention.append(a)
        watch_state["notified"] = sorted(current)
        watch_state["merge_members"] = queues
        busy = next((a for a in lines if a.startswith(BUSY_LINE)), None)
        choices = _launch_choices(plan, doc, cfg, t.budget_readings)
        if not busy or t.launched or doc.get("admission", {}).get("ok") is True:
            watch_state.pop("busy_notified_at", None)
        pages_before = {"busy": watch_state.get("busy_notified_at"),
                        "tradeoff": watch_state.get("budget_page_episode"),
                        "budget_error": watch_state.get("budget_error_episode")}
        if (busy and choices and busy_page_allowed and not t.launched and
                not watch_state.get("busy_notified_at")):
            t.attention.append(busy)
            watch_state["busy_notified_at"] = engine._iso(now)
        unknown = {name: render.budget_unknown_line(name, reading)
                   for name, reading in t.budget_readings.items()
                   if name in cfg.budgets and reading.get("verdict") == "unknown"}
        told = set(watch_state.get("budget_unknown_told", [])) & set(unknown)
        pages_before["budget"] = sorted(told)  # a known reading rearms despite unrelated delivery failure
        launched_ids = {line.split()[0] for line in t.launched}
        selected_choices = choices + [(iid, selected) for iid, selected in t.prelaunch_choices
                                      if iid in launched_ids]
        if doc.get("admission", {}).get("ok") is not False or launched_ids:
            for _, selected in selected_choices:
                if selected in unknown and selected not in told:
                    t.attention.append(unknown[selected])
                    told.add(selected)
        if told:
            watch_state["budget_unknown_told"] = sorted(told)
        else:
            watch_state.pop("budget_unknown_told", None)
        episode = doc.get("budget_episode", {})
        budget_page = (episode.get("line") if episode.get("ask") == "board" and
                       engine.budget_waiting(plan, doc, cfg, t.budget_readings) else None)
        budget_error = (f"budget escalation failed: {episode['error']}"
                        if episode.get("error") else None)
        if (budget_page and _plan_allows_launch(plan, doc) and
                doc.get("admission", {}).get("ok") is not False and
                watch_state.get("budget_page_episode") != episode.get("number", 0)):
            if key(budget_page) not in seen:  # a pre-upgrade watcher may have sent this line
                t.attention.append(budget_page)
            watch_state["budget_page_episode"] = episode.get("number", 0)
        if budget_error and watch_state.get("budget_error_episode") != episode.get("number", 0):
            t.attention.append(budget_error)
            watch_state["budget_error_episode"] = episode.get("number", 0)
        admit_told_before = watch_state.get("admit_told")
        _admit_transition(t, plan, doc, watch_state)
        doc["watch"]["last_tick"] = engine._iso(now)
        pm = dict(doc.get("pm", {}))
    if notify and t.news and pm.get("repo") and pm.get("target") and pm.get("status") != "dead":
        identity = [pm.get("session", ""), pm.get("pane", ""), pm["target"]]
        active = [(line, key, version) for line, key, version in t.dep_notices
                  if line in t.changes]
        notice = {"identity": identity,
                  "sources": sorted([key, version] for _, key, version in active)}
        previous = store.read(plan_dir).get("watch", {}).get("last_pm_dep_notice")
        duplicate = bool(active and previous == notice)
        if duplicate:
            for line, _, _ in active:
                t.changes.remove(line)
        if not t.news:
            return
        ok, why = w.coord.msg(pm["repo"], pm["target"], t.digest())
        if not ok:
            t.errors.append(f"could not message the PM: {why}")
            # Unsaid, so still owed: the next tick says the admit transition again.
            with store.transaction(plan_dir) as doc:
                ws = doc.setdefault("watch", {})
                if pages_before["busy"] is None:
                    ws.pop("busy_notified_at", None)
                else:
                    ws["busy_notified_at"] = pages_before["busy"]
                if pages_before["budget"]:
                    ws["budget_unknown_told"] = pages_before["budget"]
                else:
                    ws.pop("budget_unknown_told", None)
                if pages_before["tradeoff"] is None:
                    ws.pop("budget_page_episode", None)
                else:
                    ws["budget_page_episode"] = pages_before["tradeoff"]
                if pages_before["budget_error"] is None:
                    ws.pop("budget_error_episode", None)
                else:
                    ws["budget_error_episode"] = pages_before["budget_error"]
                if admit_told_before is None:
                    ws.pop("admit_told", None)
                else:
                    ws["admit_told"] = admit_told_before
        elif active and not duplicate:
            with store.transaction(plan_dir) as doc:
                doc.setdefault("watch", {})["last_pm_dep_notice"] = notice


def _admit_transition(t: Tick, plan, doc: dict[str, Any], watch_state: dict[str, Any]) -> None:
    """Tell the PM once when the plan's admit hook begins to hold, and once when it stops.

    Whichever command took the reading (this tick, `zamu launch --go`, `zamu admit`), the
    watcher is what says so, and it remembers what it last said rather than repeating it each
    tick (field note 2026-10-13: the repeated "box is busy" message).
    """
    if not plan.admit:
        watch_state.pop("admit_told", None)
        return
    reading = plan_admit.for_plan(plan.admit, doc.get("admit"))
    if not reading:
        return  # the hook named now has not been asked yet; say nothing either way
    # Only the hook's own answer ends a hold: an expired `until` is asked again first
    # (engine.recheck_expired_hold), never taken as the end by itself.
    now_held = plan_admit.held(reading)
    told = watch_state.get("admit_told") == "held"
    if now_held and not told:
        t.changes.append(f"admit: held ({plan_admit.describe(reading)})")
        watch_state["admit_told"] = "held"
    elif told and not now_held:
        t.changes.append("admit: hold ended")
        watch_state.pop("admit_told", None)


def cycle(ref: str | None, cfg: config.Config, base_world: Callable[[], engine.World],
          oracles_due: bool, notify: bool = True,
          force_oracles: set[str] | None = None) -> list[Tick]:
    """Pulse every plan, then allocate this tick's free slots across all ready work."""
    force_oracles = force_oracles or set()
    # A World is made for each plan. Its physical probes describe the same machine within
    # this pass, so share their readings. In particular, /proc and pane ownership were
    # re-read for every plan and every registered worker in worker_process_owners.
    first_world: engine.World | None = None
    readings: dict[tuple[str, tuple], Any] = {}
    boards: dict[str, list[dict] | None] = {}

    def shared_world() -> engine.World:
        nonlocal first_world
        w = base_world()
        if first_world is None:
            first_world = w
            w.coord = copy.copy(w.coord)
            original_board = w.coord.board

            def cached_board(repo: str):
                if repo not in boards:
                    boards[repo] = original_board(repo)
                return boards[repo]

            w.coord.board = cached_board
        else:
            w.coord = first_world.coord
        for name in ("scan", "pane_pids", "pane_pid", "pane_has_session", "pane_exists"):
            original = getattr(w, name)

            def cached(*args, _name=name, _original=original):
                key = (_name, args)
                if key not in readings:
                    readings[key] = _original(*args)
                return readings[key]

            setattr(w, name, cached)
        return w

    if ref:
        ticks = []
        for d in plan_dirs(ref):
            try:
                ticks.append(tick(d, cfg, shared_world, oracles_due or d.name in force_oracles,
                                  notify))
            except (store.StoreError, TimeoutError, OSError) as e:
                ticks.append(Tick(d.name, errors=[str(e)]))
        return ticks
    entries = []
    for d in plan_dirs(None):
        try:
            t = tick(d, cfg, shared_world, oracles_due or d.name in force_oracles, False,
                     launch=False, finish=False)
            if t.skipped:
                entries.append((d, None, None, t))
                continue
            if t.plan_changed and notify:
                _notify_plan_change(t, d, world_for(store.read(d), cfg, shared_world))
            plan = load(d / "plan.toml", name=d.name) if not t.errors and not t.plan_changed else None
            w = world_for(store.read(d), cfg, shared_world) if plan else None
            entries.append((d, plan, w, t))
        except (store.StoreError, TimeoutError, OSError) as e:
            entries.append((d, None, None, Tick(d.name, errors=[str(e)])))

    failed: set[tuple[str, str]] = set()
    launched_engines: set[str] = set()
    admission_checked = False
    box_refusal = ""
    while True:
        candidates = []
        for d, plan, w, t in entries:
            if not plan or not plan.autolaunch or w is None:
                continue
            try:
                if engine.admit_holds(plan, d, w):
                    continue
                doc = store.read(d)
                ready = engine.ready_to_fill(plan, d, cfg, w, all_candidates=True)
                resumable = engine.ready_to_resume(plan, d, cfg, w)
            except (store.StoreError, TimeoutError, OSError) as e:
                t.errors.append(str(e))
                continue
            own = len([i for i, st in graph.states(plan, doc).items() if st in graph.ACTIVE])
            for iid, parked in ([(iid, False) for iid in ready]
                                + [(iid, True) for iid in resumable]):
                if (plan.name, iid) in failed:
                    continue
                rec = doc['items'].get(iid, {})
                selected = (rec.get('engine') if parked else
                            engine._choose(plan.items[iid], cfg, engine.engine_load(plan, doc),
                                           engine.plan_budget_readings(
                                               plan, doc, cfg, engine._budget_readings(cfg, w))
                                           if cfg.budgets else {})[0])
                if selected in cfg.budgets and selected in launched_engines:
                    t.pass_holds[iid] = f"{selected} budget: one launch per pass"
                    continue
                since = engine._parse(rec.get('parked', {}).get('at', '') if parked else
                                      rec.get('ready_since', ''))
                candidates.append((own < cfg.reserve.get(plan.name, 0),
                                   cfg.priority.get(plan.name, 0), since or w.now(),
                                   plan.name, iid, d, plan, w, t, selected, parked))
        if not candidates:
            break
        candidates.sort(key=lambda c: (-int(c[0]), -c[1], c[2], c[3], c[4]))
        _, _, _, name, iid, d, plan, w, t, selected, parked = candidates[0]
        try:
            (ln,) = engine.prepare(plan, d, cfg, w, [iid], parked=parked)
            got = engine.commit_launch(plan, d, cfg, w, ln)
            t.launched.append(f"{iid}{' resumed' if parked else ''} (pane {got.get('pane', '?')})")
            if ln.engine in cfg.budgets:
                launched_engines.add(ln.engine)
        except engine.BusyError as e:
            t.pass_holds[iid] = str(e)
            if str(e).startswith("the box is busy"):
                box_refusal = str(e)
            failed.add((name, iid))
        except (engine.EngineError, LaunchError, OSError) as e:
            t.errors.append(f"could not {'resume' if parked else 'launch'} {iid}: {e}")
            t.pass_holds[iid] = str(e)
            failed.add((name, iid))
        if cfg.admission and w.box_admission and w.box_admission[0] is not None:
            admission_checked = w.box_admission[0] is True
            break  # a known reading is for this attempt only; recheck next tick

    holders = []
    for d, plan, _, _ in entries:
        if plan:
            try:
                doc = store.read(d)
            except (store.StoreError, OSError):
                continue
            if any(st in graph.ACTIVE for st in graph.states(plan, doc).values()):
                holders.append(plan.name)
    busy_winner = _busy_page_winner(entries, cfg) if cfg.admission else None
    for d, plan, w, t in entries:
        if plan is None or w is None:
            continue
        # Explain a full machine by the highest-priority plan currently holding a slot.
        try:
            with store.transaction(d) as doc:
                wait = {}
                winner = next((name for name in sorted(holders,
                               key=lambda n: (-cfg.priority.get(n, 0), n))
                               if cfg.priority.get(name, 0) > cfg.priority.get(plan.name, 0)), "")
                used, cap = engine.slots(plan, doc, cfg)
                if winner and used >= cap:
                    wait = {iid: winner for iid in graph.launchable(plan, graph.states(plan, doc))}
                doc['priority_wait'] = wait
            if plan.autolaunch:
                t.ready_holds = _ready_holds(plan, d, cfg, t,
                                             admission_checked=admission_checked,
                                             launched_engines=launched_engines,
                                             box_reading=w.box_admission,
                                             box_refusal=box_refusal)
            finish_tick(t, plan, d, cfg, w, notify,
                        busy_page_allowed=plan.name == busy_winner if cfg.admission else True)
        except (store.StoreError, TimeoutError, OSError) as e:
            t.errors.append(str(e))
    return [t for _, _, _, t in entries]


def _ready_holds(plan, plan_dir: Path, cfg: config.Config, t: Tick,
                 *, admission_checked: bool = False,
                 launched_engines: set[str] | None = None,
                 box_reading: tuple[bool | None, str] | None = None,
                 box_refusal: str = "") -> dict[str, str]:
    """Read current gates for logging, without rerunning admission or budget probes."""
    doc = store.read(plan_dir)
    ready = graph.launchable(plan, graph.states(plan, doc))
    if not ready:
        return {}
    reading = plan_admit.for_plan(plan.admit, doc.get("admit")) if plan.admit else None
    if plan_admit.held(reading):
        return {iid: f"admit hook held: {plan_admit.describe(reading)}" for iid in ready}
    if box_refusal:
        return {iid: box_refusal for iid in ready}
    admission = doc.get("admission") if cfg.admission else None
    box = (box_reading or ((admission.get("ok"), admission.get("why", ""))
                           if admission is not None else (None, "admission not checked"))) if cfg.admission else None
    _, reasons = engine.ready_launch_plan(plan, plan_dir, cfg, readings=t.budget_readings,
                                           box=box, metered_this_pass=launched_engines)
    return {iid: reasons.get(iid) or t.pass_holds.get(iid) or
            ("box admission: one launch per pass" if admission_checked else
             "no gate found; launch was not attempted") for iid in ready}


def _busy_page_winner(entries: list[tuple], cfg: config.Config) -> str | None:
    """Choose the plan the global scheduler would serve first if box admission cleared."""
    candidates = []
    for d, plan, w, t in entries:
        if plan is None or w is None:
            continue
        try:
            doc = store.read(d)
            choices = _launch_choices(plan, doc, cfg, t.budget_readings)
        except (store.StoreError, OSError):
            continue
        own = sum(st in graph.ACTIVE for st in graph.states(plan, doc).values())
        for iid, _ in choices:
            since = engine._parse(doc["items"].get(iid, {}).get("ready_since", ""))
            candidates.append((not (own < cfg.reserve.get(plan.name, 0)),
                               -cfg.priority.get(plan.name, 0), since or w.now(), plan.name, iid))
    return min(candidates)[3] if candidates else None


def plan_dirs(ref: str | None) -> list[Path]:
    if ref:
        return [config.resolve_plan_dir(ref)]
    return [config.plans_dir() / n for n in config.known_plans()]


def dry_run(ref: str | None, cfg: config.Config,
            base_world: Callable[[], engine.World]) -> list[Tick]:
    """Profile one quiet pass on a disposable copy of real plan state, without delivery."""
    source_home = config.home()
    names = ([config.resolve_plan_dir(ref).name] if ref else config.known_plans())
    sources = {name: config.resolve_plan_dir(ref) if ref else config.plans_dir() / name
               for name in names}
    with tempfile.TemporaryDirectory(prefix="zamu-watch-dry-", dir=source_home.parent) as tmp:
        snapshot = Path(tmp)
        for name, source in sources.items():
            target = snapshot / "plans" / name
            target.mkdir(parents=True)
            for filename in ("plan.toml", "state.json"):
                path = source / filename
                if path.exists():
                    shutil.copy2(path, target / filename)
        original_home = os.environ.get("ZAMU_HOME")
        os.environ["ZAMU_HOME"] = str(snapshot)
        safe_cfg = replace(cfg, max_workers=0, escalate="none", admission=(), budgets={},
                           pr_tell_workers=False, park_after_minutes=1e9)

        def safe_world() -> engine.World:
            w = base_world()
            w.coord = copy.copy(w.coord)
            w.coord.msg = lambda *args, **kwargs: (True, "")
            w.coord.ask_add = lambda *args, **kwargs: (True, "")
            w.coord.ask_dissolve = lambda *args, **kwargs: (True, "")
            w.run = lambda argv: (2, "", "dry run: command disabled")
            w.oracle_run = lambda argv, cwd, timeout: (2, "dry run: oracle disabled")
            w.admit_run = lambda argv, cwd, timeout, env: (2, "", "dry run: hook disabled")
            w.pane_send = lambda pane, text: False
            return w

        try:
            return cycle(names[0] if ref else None, safe_cfg, safe_world, False, notify=False)
        finally:
            if original_home is None:
                os.environ.pop("ZAMU_HOME", None)
            else:
                os.environ["ZAMU_HOME"] = original_home


class AlreadyRunning(RuntimeError):
    pass


def _single_instance(name: str) -> int:
    """Hold an exclusive lock for this process's life; a second watcher refuses to start."""
    config.home().mkdir(parents=True, exist_ok=True)
    fd = os.open(config.home() / f".{name}.lock", os.O_RDWR | os.O_CREAT, 0o644)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(fd)
        raise AlreadyRunning(f"another `zamu watch` holds {config.home() / f'.{name}.lock'}; "
                             "`zamu service status` shows whether it is the service.") from None
    return fd


def log(line: str) -> None:
    p = config.home() / "watch.log"
    try:
        if p.exists() and p.stat().st_size > 1_000_000:
            tail = p.read_text()[-200_000:]
            p.write_text(tail[tail.find("\n") + 1:])
        with open(p, "a") as f:
            f.write(f"{dt.datetime.now(dt.timezone.utc).isoformat(timespec='seconds')} {line}\n")
    except OSError:
        pass


def run(ref: str | None, interval: float, oracle_interval: float, once: bool,
        exit_on_news: bool, base_world: Callable[[], engine.World],
        out: Callable[[str], None] = print) -> int:
    lock = _single_instance("watch-" + (Path(ref).name if ref else "all"))
    stop = {"now": False}

    def _term(*_a):
        stop["now"] = True
    signal.signal(signal.SIGTERM, _term)
    last_oracles = 0.0
    force_oracles: set[str] = set()
    prior_holds: dict[tuple[str, str], str] = {}
    log(f"start: plans={ref or 'all'} interval={interval}s oracles every {oracle_interval}s")
    try:
        while not stop["now"]:
            cfg = config.load()  # re-read: a raised cap or new engine takes effect next tick
            due = time.monotonic() - last_oracles >= oracle_interval
            if due:
                last_oracles = time.monotonic()
            news = []
            ticks = cycle(ref, cfg, base_world, due, notify=not exit_on_news,
                          force_oracles=force_oracles)
            force_oracles = {t.plan for t in ticks if t.plan_changed}
            for t in ticks:
                for iid, reason in t.ready_holds.items():
                    if prior_holds.get((t.plan, iid)) != reason:
                        log(f"ready {t.plan}/{iid}: {reason}")
                if t.news:
                    log(t.digest())
                    news.append(t.digest())
            prior_holds = {(t.plan, iid): reason for t in ticks
                           for iid, reason in t.ready_holds.items()}
            if news and (exit_on_news or once):
                out("\n".join(news))
                return 0
            if once:
                return 0
            for _ in range(int(interval * 10)):
                if stop["now"]:
                    break
                time.sleep(0.1)
    finally:
        log("stop")
        os.close(lock)
    return 0


# --- the service ---------------------------------------------------------------------------

UNIT = "zamu-watch.service"

SHIM = """#!/bin/sh
# Stable entry point for the zamu plugin, written by `zamu service install`. The plugin's own
# path changes on every update; this follows Claude Code's install record instead.
d=$(python3 -c 'import json,os,sys
p=os.path.expanduser("~/.claude/plugins/installed_plugins.json")
try: print(json.load(open(p))["plugins"]["zamu@zamu"][0]["installPath"])
except Exception: sys.exit(1)') || d={fallback}
exec "$d/bin/zamu" "$@"
"""


def service_files(plugin_root: Path, env: dict[str, str]) -> tuple[Path, str, Path, str]:
    shim = Path("~/.local/share/zamu/bin/zamu").expanduser()
    unit = Path("~/.config/systemd/user").expanduser() / UNIT
    envs = "".join(f'Environment="{k}={v}"\n' for k, v in sorted(env.items()))
    body = f"""[Unit]
Description=zamu watch: launch ready work into free slots, and wake each plan's PM when it needs judgement
After=default.target

[Service]
ExecStart={shim} watch
Restart=on-failure
RestartSec=30
Nice=10
{envs}
[Install]
WantedBy=default.target
"""
    return shim, SHIM.format(fallback=str(plugin_root)), unit, body


SERVICE_ENV = ("PATH", "ZAMU_HOME", "ZAMU_CONFIG", "ZAMU_USER", "SESSION_COORD_USER",
               "FOREMAN_HOME", "FOREMAN_CONFIG", "FOREMAN_USER", "TMUX_TMPDIR",
               # Tool drift reads the PM account's config directory and CLI list.
               "CLAUDE_CONFIG_DIR", "ZAMU_DEP_CLIS")
