"""The PM's verbs: pulse, launch, report, mark, attach.

Every verb reads the plan and the state from disk, does its work, and writes what it learned
back before returning. Nothing is carried between calls in memory, which is the whole of the
crash-and-restart story: there is nothing to lose.

The world -- session-coord, git, tmux, gh, the clock -- comes in through `World`, so each verb
can be tested against fakes and the acceptance scenarios run without a tmux server or a network.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import os
import re
import shlex
import subprocess
import time
import uuid
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Callable

from . import budgets, deps as deps_mod, discoveries, doorbell, graph, launch as launch_mod, oracles, pane as pane_mod, plan_admit as admit_mod, procs as procs_mod, prwatch, store, trust as trust_mod
from .config import Config, ConfigError, ModelSpec
from .coord import Coord
from .plan import Item, Plan

REPORT_STATES = ("running", "review", "done", "stuck", "waiting")
#: Flags a report sets and a later `running`/`review`/`done` clears. `stuck`: the worker cannot go
#: on. `waiting`: it is paused on a named target, or on the user when none is named.
FLAGS = ("stuck", "waiting")
MARK_STATES = ("done", "abandoned", "reset")
CROCKFORD = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"


def utcnow() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc).replace(microsecond=0)


@dataclass
class World:
    coord: Coord = field(default_factory=Coord)
    oracle_run: oracles.Runner = oracles.default_runner
    run: launch_mod.Run = launch_mod.default_run
    #: (Claude config directory, exact workspace root) -> trusted, untrusted, or unreadable.
    workspace_trust: Callable[[str, str], "bool | None"] = lambda account, root: trust_mod.workspace_trusted(account, root)
    now: Callable[[], dt.datetime] = utcnow
    tmux_session: Callable[[], str] = lambda: ""
    cwd: Callable[[], str] = lambda: str(Path.cwd())
    pane: Callable[[], str] = lambda: os.environ.get("TMUX_PANE", "")
    #: Whether a pane id exists, or None when tmux could not be asked. Existence is not ownership.
    pane_exists: Callable[[str], "bool | None"] = lambda pane: None
    #: (pane, session id) -> True if a process in that pane carries the session id in its argv,
    #: False if not, None if tmux or the process table could not be read.
    pane_has_session: Callable[[str, str], "bool | None"] = lambda pane, sid: None
    #: Every process, or None when the process table cannot be read.
    scan: Callable[[], "list[procs_mod.Proc] | None"] = lambda: None
    #: A pane's last activity as epoch seconds, or None when tmux cannot say.
    pane_activity: Callable[[str], "float | None"] = lambda pane: None
    #: The visible screen only, or None when tmux could not capture it.
    pane_capture: Callable[[str], "str | None"] = lambda pane: None
    #: Send literal text or one Enter to a pane; False means tmux refused.
    pane_send: Callable[[str, "str | None"], bool] = lambda pane, text: False
    #: The pid of every tmux pane's process, or None when tmux cannot be asked. Anything under
    #: a pane is somebody's live session and is never reaped.
    pane_pids: Callable[[], "list[int] | None"] = lambda: None
    pane_pid: Callable[[str], "int | None"] = lambda pane: None
    #: The pane's current directory, or None when tmux could not be asked.
    pane_cwd: Callable[[str], "str | None"] = lambda pane: None
    merge_locked: Callable[[str], "bool | None"] | None = None
    codex_session: Callable[[str, str], "str | None"] = lambda tree, since: None
    budget_run: Callable[[list[str]], tuple[int, str, str]] | None = None
    #: Runs a plan's admit hook: (argv, cwd, timeout, env) -> (rc, out, err). None: subprocess.
    admit_run: "admit_mod.Runner | None" = None
    #: Admit readings this World has already taken, by plan directory. A World lives for one
    #: command or one watcher tick, so a plan's hook runs at most once in either.
    admit_seen: dict = field(default_factory=dict)
    #: Last box admission reading in this command or watcher tick, including an unreadable one.
    box_admission: tuple[bool | None, str] | None = None
    #: The tool sources a plan depends on (deps.discover by default), for dependency drift.
    dep_sources: "Callable[[Plan], list[deps_mod.Source]] | None" = None
    which: Callable[[str], "str | None"] = deps_mod.default_which
    monotonic: Callable[[], float] = time.monotonic
    sleep: Callable[[float], None] = time.sleep


class EngineError(RuntimeError):
    """A verb refused. The message says why and what to do instead."""


class ParkedReportError(EngineError):
    """A running report cannot unpark a saved conversation."""


class BusyError(EngineError):
    """Admission refused a launch; a watcher may retry silently next tick."""


class AdmitHeld(BusyError):
    """The plan's own admit hook holds launches: not now, or it could not be asked."""


def _require_workspace_trust(ln: launch_mod.Launch, world: World) -> None:
    if ln.engine != "claude":
        return
    verdict = world.workspace_trust(ln.claude_config_dir, ln.worktree)
    if verdict is True:
        return
    state = trust_mod.state_path(ln.claude_config_dir)
    setup = [step.shell() for step in ln.steps if step.argv[:2] == ("git", "-C")]
    env = (["env", "-u", "CLAUDE_CONFIG_DIR"] if
           not ln.claude_config_dir or Path(ln.claude_config_dir).expanduser() == Path.home() / ".claude" else
           ["env", f"CLAUDE_CONFIG_DIR={ln.claude_config_dir}"])
    setup.append(f"cd {shlex.quote(ln.worktree)} && {shlex.join([*env, 'claude'])}")
    reason = "not trusted" if verdict is False else f"trust state {state} is unreadable"
    raise EngineError(f"Claude workspace {ln.worktree} is {reason} for account {state}. "
                      f"Run {' && '.join(setup)}, choose 'Yes, I trust this folder', "
                      "exit Claude, then retry zamu.")


def _iso(t: dt.datetime) -> str:
    return t.isoformat()


def _parse(s: str) -> dt.datetime | None:
    try:
        return dt.datetime.fromisoformat(s) if s else None
    except ValueError:
        return None


def ask_tag(plan: Plan, item_id: str, kind: str = "Q") -> str:
    """A stable tag per (plan, item), so filing twice is visibly the same ask."""
    h = int.from_bytes(hashlib.sha256(f"{plan.name}\0{item_id}".encode()).digest()[:4], "big")
    return f"{kind}-" + "".join(CROCKFORD[(h >> (5 * i)) & 31] for i in range(4))


def user_name() -> str:
    from .config import env
    return env("USER") or os.environ.get("SESSION_COORD_USER") or "the user"


def waits_on_user(it: Item) -> bool:
    w = it.waiting_on.strip().lower()
    return bool(w) and w in ("user", user_name().lower())


def waited_days(doc: dict[str, Any], iid: str, now: dt.datetime) -> float | None:
    since = _parse(doc["items"].get(iid, {}).get("ready_since", ""))
    return (now - since).total_seconds() / 86400 if since else None


def ask_due(plan: Plan, doc: dict[str, Any], it: Item, sts: dict[str, str],
            now: dt.datetime) -> tuple[bool, str]:
    """Whether a decision's `ask_when` has arrived, and the condition, for the board."""
    if not it.ask_when:
        return True, ""
    from .plan import parse_ask_when
    cond = parse_ask_when(it.ask_when, plan.items)
    if cond[0] == "date":
        return now.date() >= cond[1], it.ask_when
    _, other, days = cond
    if sts[other] in graph.FINAL:
        return False, f"{other} finished; not needed"
    waited = waited_days(doc, other, now)
    return (waited is not None and waited > days), it.ask_when


def _event(plan_dir: Path, now: dt.datetime, item: str, what: str, **kw: Any) -> None:
    store.append_event(plan_dir, {"t": _iso(now), "item": item, "what": what, **kw})


def _clear_flags(rec: dict[str, Any]) -> None:
    for f in FLAGS:
        rec.pop(f, None)
    rec.pop("wait_target", None)
    rec.pop("retired_wait", None)


def _file_fingerprint(path: str) -> list[int] | str | None:
    """None means the file could not be checked; missing is a known state."""
    try:
        stat = Path(path).stat()
    except FileNotFoundError:
        return "missing"
    except OSError:
        return None
    return [stat.st_mtime_ns, stat.st_size]


def _wait_target(raw: str, cwd: str, repo: str, world: World) -> dict[str, Any]:
    value = raw.strip()
    explicit_file = value.startswith("file:")
    explicit_ask = value.startswith("ask:")
    if explicit_file or explicit_ask:
        value = value.split(":", 1)[1]
        if not value:
            raise EngineError("--on file: needs a path" if explicit_file else
                              "--on ask: needs an A- or Q- id")
    if value == "pm":
        if not (explicit_file or explicit_ask):
            return {"kind": "pm", "value": "pm"}
    ask_values = re.split(r"[\s,]+", value.strip())
    asks_named = bool(ask_values) and all(re.fullmatch(r"[AQ]-[A-Z0-9]+", v)
                                               for v in ask_values)
    if explicit_ask and not asks_named:
        raise EngineError("--on ask: needs an A- or Q- id")
    if explicit_ask or (not explicit_file and asks_named):
        if not repo:
            raise EngineError("an ask target needs the item's repo for tagged and session-coord")
        opened = world.coord.open_asks(repo)
        ids = list(dict.fromkeys(ask_values))
        if len(ids) == 1:
            return {"kind": "ask", "value": ids[0],
                    "observed_open": None if opened is None else ids[0] in opened}
        return {"kind": "asks", "values": ids,
                "observed_open": None if opened is None else sorted(set(ids) & opened)}
    path = Path(value).expanduser()
    if value and (explicit_file or path.is_absolute() or "/" in value or value.startswith(".") or path.suffix or
                  (Path(cwd) / path).exists()):
        resolved = str(path if path.is_absolute() else Path(cwd) / path)
        fingerprint = _file_fingerprint(resolved)
        if fingerprint is None:
            raise EngineError(f"cannot stat waiting target {resolved}")
        return {"kind": "file", "value": resolved, "fingerprint": fingerprint}
    raise EngineError("session targets cannot be observed through session-coord; use a file, ask id, or pm")


def _rec(doc: dict[str, Any], iid: str) -> dict[str, Any]:
    return doc["items"].setdefault(iid, {})


ASK_IDS = re.compile(r"\b[AQ]-[A-Z0-9]+\b")


def _ask_target_ids(target: dict[str, Any]) -> list[str]:
    if target.get("kind") == "ask":
        return [target["value"]]
    if target.get("kind") == "asks":
        return target["values"]
    return []


def _ask_target_seen(target: dict[str, Any]) -> set[str]:
    seen = target.get("observed_open")
    if target.get("kind") == "ask":
        return {target["value"]} if seen else set()
    return set(seen or [])


def retired_named_wait(doc: dict[str, Any], rec: dict[str, Any]) -> bool:
    """The item still has the exact named ask wait for which its worker retired."""
    saved = rec.get("retired_wait", {})
    target = rec.get("wait_target", {})
    return bool(saved and doc.get("workers", {}).get(rec.get("wid", ""), {}).get("worker") == "retired"
                and rec.get("waiting") == saved.get("line")
                and _ask_target_ids(target) == saved.get("asks")
                and not target.get("changed"))


def _inferred_ask_target(line: str, repo: str, world: World,
                         ask_queues: dict[str, set[str] | None] | None = None) -> dict[str, Any] | None:
    """Track the open named asks; note any that were already closed at observation."""
    named = list(dict.fromkeys(ASK_IDS.findall(line)))
    if not named or not repo:
        return None
    if ask_queues is None:
        opened = world.coord.open_asks(repo)
    else:
        if repo not in ask_queues:
            ask_queues[repo] = world.coord.open_asks(repo)
        opened = ask_queues[repo]
    if opened is None:
        return None
    live = [ident for ident in named if ident in opened]
    if not live:
        return None
    target = ({"kind": "ask", "value": live[0], "observed_open": True}
              if len(live) == 1 else
              {"kind": "asks", "values": live, "observed_open": live})
    closed = [ident for ident in named if ident not in opened]
    if closed:
        target["initial_closed"] = closed
    return target


def _initial_ask_change(iid: str, target: dict[str, Any] | None) -> None:
    if target is None:
        return
    closed = target.pop("initial_closed", [])
    if closed:
        target["change_line"] = (f"{iid}: ask{'s' if len(closed) > 1 else ''} "
                                 f"{', '.join(closed)} already closed when it reported waiting; "
                                 "other named asks remain open")


def _pane_tree(world: World, pane: str,
               ps: list[procs_mod.Proc] | None) -> list[procs_mod.Proc] | None:
    root = world.pane_pid(pane)
    if root is None or ps is None:
        return None
    by_parent: dict[int, list[procs_mod.Proc]] = {}
    for p in ps:
        by_parent.setdefault(p.ppid, []).append(p)
    out, todo, seen = [], [root], set()
    while todo:
        pid = todo.pop()
        if pid in seen:
            continue
        seen.add(pid)
        p = next((p for p in ps if p.pid == pid), None)
        if p is not None:
            out.append(p)
        todo.extend(p.pid for p in by_parent.get(pid, []))
    return out if out and out[0].pid == root else None


def _only_reporter_in_tree(tree: list[procs_mod.Proc], reporter_pid: int | None) -> bool:
    """The report command and its shell ancestors may be the only extra processes."""
    if reporter_pid is None:
        return False
    by_pid = {p.pid: p for p in tree}
    if reporter_pid not in by_pid:
        return False
    ancestors = set()
    pid = reporter_pid
    while pid in by_pid and pid not in ancestors:
        ancestors.add(pid)
        pid = by_pid[pid].ppid
    return all(p.pid in ancestors for p in tree)


def park_due(plan: Plan, plan_dir: Path, cfg: Config, world: World, *,
             force_review: set[str] | None = None, only: set[str] | None = None,
             reporter_pid: int | None = None,
             companions: set[str] | None = None) -> list[str]:
    """Park proved idle windows after a blocked report or sustained quiet pane and CPU."""
    now = world.now()
    changes = []
    with store.locked(plan_dir):
        doc = store.read(plan_dir)
        processes: list[procs_mod.Proc] | None = None
        scanned = False
        for iid, it in plan.items.items():
            if only is not None and iid not in only:
                continue
            rec = doc.get("items", {}).get(iid, {})
            if iid in (force_review or set()) and graph.states(plan, doc)[iid] != "review":
                continue
            force = (graph.states(plan, doc)[iid] == "review" and
                     (it.merged_by == "external" or iid in (force_review or set())))
            def refuse(reason: str) -> None:
                if force:
                    rec["park_refusal"] = reason

            if graph.states(plan, doc)[iid] in graph.ACTIVE and not rec.get("ours"):
                last = _parse(rec.get("last_report", ""))
                if ((rec.get("waiting") or rec.get("stuck")) and last and
                        (now - last).total_seconds() >= cfg.park_after_minutes * 60):
                    rec["park_refusal"] = "window ownership and resume path are not proven"
                elif force:
                    rec["park_refusal"] = "window ownership is not proven (ours is false)"
                else:
                    rec.pop("park_refusal", None)
                continue
            if (graph.states(plan, doc)[iid] not in graph.ACTIVE or
                    rec.get("worker") not in ("live", "starting") or not rec.get("ours") or
                    not rec.get("pane") or not rec.get("worktree")):
                refuse("worker is not live or its pane or worktree is missing: "
                       f"worker={rec.get('worker', '?')}, pane={rec.get('pane') or '-'}, "
                       f"worktree={rec.get('worktree') or '-'}")
                continue
            pane = rec["pane"]
            bell = doc.get("workers", {}).get(rec.get("wid") or iid, {}).get("doorbell", {})
            if (bell.get("state") in ("queued", "unconfirmed", "submitted") and
                    bell.get("pane", pane) == pane):
                if iid in (force_review or set()):
                    rec["park_refusal"] = f"worker has unread doorbell {bell['state']} in pane {pane}"
                continue  # wait for the inbox pass to prove this wake was consumed
            rec.pop("park_refusal", None)
            identity = rec.get("token") or rec.get("session")
            if not identity:
                refuse("pane ownership cannot be checked: no recorded token or session")
                continue
            owner = world.pane_has_session(pane, identity)
            if owner is not True:
                refuse(f"pane {pane} ownership {'could not be read' if owner is None else 'does not match'} "
                       f"recorded identity {identity[:8]}")
                continue
            siblings = companions or set()
            if companions is not None:
                worker = doc.get("workers", {}).get(rec.get("wid"), {})
                current = {other for other in worker.get("items", [])
                           if graph.states(plan, doc).get(other) in graph.ACTIVE}
                if current != {iid, *siblings}:
                    refuse(f"worker item set changed: expected {', '.join(sorted({iid, *siblings}))}, "
                           f"found {', '.join(sorted(current))}")
                    continue
            if siblings and any(
                graph.states(plan, doc).get(other) not in graph.ACTIVE or
                (graph.states(plan, doc)[other] == "running" and
                 not (doc["items"][other].get("waiting") or doc["items"][other].get("stuck"))) or
                any(doc["items"][other].get(key) != rec.get(key)
                    for key in ("wid", "pane", "worktree", "session", "token", "engine", "ours"))
                for other in siblings
            ):
                refuse("companion item is active, not waiting, or has a different worker identity")
                continue
            if not scanned:
                processes = world.scan()
                scanned = True
            tree = _pane_tree(world, pane, processes)
            activity = world.pane_activity(pane)
            if tree is None:
                refuse(f"pane {pane} process tree could not be read")
                continue
            if activity is None:
                refuse(f"pane {pane} activity could not be read")
                continue
            tree = [p for p in tree if not procs_mod.is_ssh_controlmaster_mux(p)]
            # The root shell and engine are expected. An extra process can be a merge/CI
            # tool waiting on the world; an idle CPU reading must never hide that work.
            signature = {p.key: p.cpu for p in tree}
            previous = rec.get("park_sample", {})
            since = (previous.get("since") if previous.get("cpu") == signature and
                     previous.get("last_report") == rec.get("last_report") else _iso(now))
            rec["park_sample"] = {"cpu": signature, "since": since,
                                  "last_report": rec.get("last_report")}
            if len(tree) > 2 and not (force and _only_reporter_in_tree(tree, reporter_pid)):
                engine_name = rec.get("engine", "claude")
                expected = next((p for p in tree[1:] if p.cmd.split()
                                 and engine_name in p.cmd.split()[0]), tree[1])
                extras = [p for p in tree[1:] if p.pid != expected.pid]
                shown = ", ".join(f"pid {p.pid} ({' '.join(p.cmd.split())[:100] or '?'})"
                                  for p in extras[:3])
                refuse(f"extra process in pane tree: {shown}")
                continue
            stable = _parse(since)
            if stable is None or (not force and
                    (now - stable).total_seconds() < cfg.park_after_minutes * 60):
                if stable is None:
                    refuse("pane process sample time could not be read")
                continue
            blocked = rec.get("waiting") or rec.get("stuck")
            last = _parse(rec.get("last_report", ""))
            reported_long = bool(blocked and last and
                                 (now - last).total_seconds() >= cfg.park_after_minutes * 60)
            quiet_long = (graph.states(plan, doc)[iid] == "running" and last and
                          (now - last).total_seconds() >= cfg.park_after_minutes * 60 and
                          now.timestamp() - activity >= cfg.park_after_minutes * 60)
            if not (force or reported_long or quiet_long):
                refuse("worker is still active and has not waited long enough to park")
                continue
            capture = world.pane_capture(pane)
            if ((capture is not None and pane_mod.background_shells_running(capture)) or
                    (capture is None and rec.get("pane_shells_running"))):
                refuse("pane shows a background shell still running")
                continue
            session = rec.get("session") if rec.get("engine", "claude") == "claude" else rec.get("codex_session")
            if rec.get("engine") == "codex" and not session:
                session = world.codex_session(rec["worktree"], rec.get("launched", ""))
                if session:
                    rec["codex_session"] = session
            if not session or rec.get("engine", "claude") not in ("claude", "codex"):
                rec["park_refusal"] = "no proven resumable conversation; keep the worker live"
                continue
            rec.pop("park_refusal", None)
            locked = (world.merge_locked or world.coord.merge_locked)(it.repo) if not force else False
            if not force and locked is not False:
                refuse("merge lock is held or could not be checked")
                continue
            try:
                rc, out, _err = world.run(["git", "-C", rec["worktree"], "status", "--porcelain",
                                           "--untracked-files=all"])
            except (OSError, subprocess.TimeoutExpired) as exc:
                refuse(f"git status could not inspect worktree: {exc}")
                continue
            if rc != 0:
                refuse(f"git status failed with exit {rc}")
                continue
            dirty = [line[3:] for line in out.splitlines() if len(line) >= 4]
            reason = ("external PR review" if force and it.merged_by == "external" else
                      "PR review" if force else
                      blocked or f"pane quiet and process tree idle for {cfg.park_after_minutes:g}m")
            # The window is about to close, and with it the only record of what the worker
            # last showed; a wait round on a parked worker reads this instead.
            tail = pane_mod.tail(capture) if capture is not None else None
            wait_since = (rec.get("last_report") if blocked else
                          _iso(max(t for t in (stable, last, dt.datetime.fromtimestamp(
                              activity, dt.timezone.utc).replace(microsecond=0)) if t)))
            asks = sorted(set(ASK_IDS.findall(reason)))
            open_asks = world.coord.open_asks(it.repo) if asks else None
            try:
                rc, _out, _err = world.run(["tmux", "kill-window", "-t", pane])
            except (OSError, subprocess.TimeoutExpired) as exc:
                refuse(f"tmux could not close pane {pane}: {exc}")
                continue
            if rc != 0:
                refuse(f"tmux could not close pane {pane}: exit {rc}")
                continue
            prior_state = graph.states(plan, doc)[iid]
            rec["state"] = "parked"
            rec["worker"] = "parked"
            rec.pop("park_refusal", None)
            rec["parked"] = {"at": _iso(now), "reason": reason, "asks": asks,
                             "asks_seen": sorted(set(asks) & open_asks) if open_asks is not None else [],
                             "prior_state": prior_state,
                             "last_report": rec.get("last_report", ""),
                             "last_line": rec.get("last_line", ""), "dirty": dirty,
                             "session": session, "engine": rec.get("engine", "claude"),
                             "worktree": rec["worktree"], "tail": tail,
                             "quote": rec.get("pane_quote", ""),
                             "wait_since": wait_since}
            wid = rec.get("wid")
            if wid in doc.get("workers", {}):
                doc["workers"][wid]["worker"] = "parked"
                doc["workers"][wid]["pane"] = ""
            rec["pane"] = ""
            changes.append(f"{iid} parked: {reason}")
            _event(plan_dir, now, iid, "park", reason=reason, asks=asks, dirty=dirty)
            for other in sorted(siblings):
                sibling = doc["items"][other]
                prior = graph.states(plan, doc)[other]
                sibling_reason = sibling.get("waiting") or sibling.get("stuck") or "PR review"
                sibling_asks = sorted(set(ASK_IDS.findall(sibling_reason)))
                sibling_open = world.coord.open_asks(plan.items[other].repo) if sibling_asks else None
                sibling["parked"] = dict(rec["parked"], reason=sibling_reason,
                                         asks=sibling_asks,
                                         asks_seen=sorted(set(sibling_asks) & sibling_open)
                                         if sibling_open is not None else [],
                                         prior_state=prior,
                                         last_report=sibling.get("last_report", ""),
                                         last_line=sibling.get("last_line", ""),
                                         quote=sibling.get("pane_quote", ""),
                                         wait_since=sibling.get("last_report") or wait_since)
                sibling["state"] = "parked"
                sibling["worker"] = "parked"
                sibling["pane"] = ""
                changes.append(f"{other} parked: {sibling_reason}")
                _event(plan_dir, now, other, "park", reason=sibling_reason,
                       asks=sibling_asks, dirty=dirty)
        store.write(plan_dir, doc)
    return changes


# --- pulse --------------------------------------------------------------------------------

def _needs_oracle(it: Item, st: str) -> bool:
    return st not in graph.FINAL and bool(it.oracle) and not oracles.is_manual(it.oracle)


def _plan_current(plan: Plan) -> bool | None:
    """Whether the file still has the bytes this loaded plan parsed; None if unreadable."""
    try:
        return hashlib.sha256(plan.path.read_bytes()).hexdigest() == plan.source_hash
    except OSError:
        return None


@dataclass(frozen=True)
class ReportRead:
    identity: tuple[int, int] | None
    restarted: bool
    lines: tuple[tuple[int, str], ...]
    digest: str
    data: bytes = b""


def _report_lines(path: Path, offset: int, identity: list[int] | None,
                  digest: str) -> ReportRead | None:
    """Read complete lines, restarting if the consumed prefix was replaced or rewritten."""
    try:
        with path.open("rb") as f:
            stat = os.fstat(f.fileno())
            file_id = (stat.st_dev, stat.st_ino)
            data = f.read()
    except FileNotFoundError:
        return None if offset else ReportRead(None, False, (), "")
    except OSError:
        return None
    prefix_matches = offset <= len(data) and bool(digest) and \
        hashlib.sha256(data[:offset]).hexdigest() == digest
    restarted = offset > len(data) or (offset > 0 and bool(digest) and not prefix_matches) or \
        (offset > 0 and identity is not None and tuple(identity) != file_id and not prefix_matches)
    start = 0 if restarted else offset
    out = []
    pos = start
    for raw in data[start:].split(b"\n")[:-1]:
        pos += len(raw) + 1
        try:
            out.append((pos, raw.removesuffix(b"\r").decode("utf-8")))
        except UnicodeDecodeError:
            out.append((pos, ""))
    return ReportRead(file_id, restarted, tuple(out),
                      hashlib.sha256(data[:pos]).hexdigest(), data)


def _parse_report_line(raw: str) -> tuple[dt.datetime, str, str] | None:
    parts = raw.split(" ", 2)
    if len(parts) != 3 or parts[1] not in REPORT_STATES or not parts[2].strip():
        return None
    when = _parse(parts[0])
    if when is None or when.tzinfo is None:
        return None
    return when, parts[1], parts[2]


def _pending_worktree_proofs(plan: Plan, doc: dict[str, Any], world: World,
                             reported_iid: str = "") -> dict[str, tuple[str, str, str]]:
    """Read positive location proofs outside the state lock before promoting a planned tree."""
    proofs = {}
    boards: dict[str, list[dict] | None] = {}
    for wid, w in doc.get("workers", {}).items():
        pending, pane = w.get("pending_worktree", ""), w.get("pane", "")
        if not pending or not pane or not Path(pending).is_dir():
            continue
        cwd = world.pane_cwd(pane)
        at_pending = bool(cwd and Path(cwd).resolve() == Path(pending).resolve())
        if (not at_pending and reported_iid in w.get("items", []) and
                doc.get("items", {}).get(reported_iid, {}).get("worktree") == pending and
                world.pane() == pane and Path(world.cwd()).resolve() == Path(pending).resolve()):
            at_pending = True
        if not at_pending:
            repos = {plan.items[iid].repo for iid in w.get("items", [])
                     if iid in plan.items and
                     doc.get("items", {}).get(iid, {}).get("worktree") == pending}
            if len(repos) == 1:
                repo = repos.pop()
                if repo not in boards:
                    board = getattr(world.coord, "board", None)
                    boards[repo] = board(repo) if board else None
                rows = boards[repo]
                matches = ([row for row in rows if row.get("pane") == pane and
                            (not w.get("session") or row.get("session_id") == w["session"]) and
                            (not row.get("engine") or row["engine"] == w.get("engine"))]
                           if rows is not None else [])
                at_pending = (len(matches) == 1 and matches[0].get("workdir") and
                              Path(matches[0]["workdir"]).resolve() == Path(pending).resolve() and
                              world.pane_exists(pane) is True)
        if at_pending:
            proofs[wid] = w.get("worktree", ""), pending, pane
    return proofs


def _promote_pending_worktrees(doc: dict[str, Any], proofs: dict[str, tuple[str, str, str]]) -> None:
    for wid, (actual, pending, pane) in proofs.items():
        w = doc.get("workers", {}).get(wid)
        if (w and w.get("worktree", "") == actual and w.get("pending_worktree") == pending
                and w.get("pane") == pane and Path(pending).is_dir()):
            w["worktree"] = pending
            w.pop("pending_worktree", None)


def _registered_worktree_matches(rec: dict[str, Any], worker: dict[str, Any],
                                 workdir: str) -> bool:
    """A reused worker may still be in its old tree or have reached its planned tree."""
    current = worker.get("worktree") or rec.get("worktree")
    allowed = {path for path in (current, worker.get("pending_worktree")) if path}
    return not workdir or not allowed or Path(workdir).resolve() in {
        Path(path).resolve() for path in allowed}


def pulse(plan: Plan, plan_dir: Path, cfg: Config, world: World,
          oracles_due: bool = True, notify_parks: bool = True,
          notify_reports: bool = True) -> dict[str, Any]:
    """Check oracles and workers, file escalations, and return what changed.

    Oracles and session-coord are consulted outside the lock, because a slow `gh` would
    otherwise hold every worker's `report` waiting. Their results are then applied in one
    transaction against a fresh read, so a report that landed meanwhile is not overwritten.
    """
    if plan.source_hash is not None and _plan_current(plan) is not True:
        return {"changes": [], "rounds": [], "budget_readings": {}, "plan_changed": True}
    now = world.now()
    snap = store.read(plan_dir)
    worktree_proofs = _pending_worktree_proofs(plan, snap, world)
    sts = graph.states(plan, snap)
    ask_queues: dict[str, set[str] | None] = {}
    prior_wait_targets = {}
    for iid, it in plan.items.items():
        rec = snap["items"].get(iid, {})
        if sts[iid] not in graph.ACTIVE + graph.PARKED or not rec.get("waiting") or rec.get("wait_target"):
            continue
        target = _inferred_ask_target(rec["waiting"], it.repo, world, ask_queues)
        if target:
            prior_wait_targets[iid] = (rec["waiting"], rec.get("last_report"), target)
    admit_reading = (plan_admit(plan, plan_dir, world)
                     if plan.autolaunch and plan.admit and graph.launchable(plan, sts)
                     else None)

    file_reports: dict[str, tuple[str, str, int, list[int] | None, str, ReportRead | None,
                                  list[tuple[int, str, tuple | None, oracles.Verdict | None,
                                             dict[str, Any] | None]]]] = {}
    for iid, it in plan.items.items():
        rec = snap["items"].get(iid, {})
        if sts[iid] not in graph.ACTIVE or not rec.get("worktree"):
            continue
        path = Path(rec["worktree"]) / ".zamu" / "reports"
        path_str = str(path)
        same_path = rec.get("report_path", path_str) == path_str
        offset = rec.get("report_offset", 0) if same_path else 0
        old_id = rec.get("report_identity") if same_path else None
        old_digest = rec.get("report_digest", "") if same_path else ""
        read = _report_lines(path, offset, old_id, old_digest)
        pending = []
        for end, raw in read.lines if read is not None else ():
            parsed = _parse_report_line(raw)
            verdict = None
            if parsed and parsed[1] == "done" and it.oracle and not oracles.is_manual(it.oracle):
                cwd = it.repo if it.repo and Path(it.repo).is_dir() else str(plan_dir)
                verdict = oracles.check(it.oracle, cwd, world.oracle_run)
            target = (_inferred_ask_target(parsed[2], it.repo, world, ask_queues)
                      if parsed and parsed[1] == "waiting" else None)
            pending.append((end, raw, parsed, verdict, target))
        file_reports[iid] = rec["worktree"], path_str, offset, old_id, old_digest, read, pending

    verdicts: dict[str, oracles.Verdict] = {}
    for iid, it in plan.items.items():
        if oracles_due and _needs_oracle(it, sts[iid]):
            cwd = it.repo if it.repo and Path(it.repo).is_dir() else str(plan_dir)
            verdicts[iid] = oracles.check(it.oracle, cwd, world.oracle_run)

    live_by_repo: dict[str, set[str] | None] = {}
    for iid, it in plan.items.items():
        if sts[iid] in graph.ACTIVE and snap["items"].get(iid, {}).get("session") and it.repo:
            if it.repo not in live_by_repo:
                live_by_repo[it.repo] = world.coord.live_sessions(it.repo)

    registry_proofs: dict[str, str] = {}
    registry_seen: dict[str, tuple[int, str]] = {}
    registry_unreadable: set[str] = set()
    for wid, worker in snap.get("workers", {}).items():
        if worker.get("worker") == "retired" or not worker.get("session"):
            continue
        repo = next((plan.items[i].repo for i in worker.get("items", []) if i in plan.items), "")
        repo = repo or worker.get("worktree", "")
        if not repo:
            continue
        if repo not in live_by_repo:
            live_by_repo[repo] = world.coord.live_sessions(repo)
        live = live_by_repo[repo]
        if live is None:
            registry_unreadable.add(wid)
        rows = getattr(world.coord, "last_rows_by_repo", {}).get(repo, [])
        row = next((r for r in rows if r.get("session_id") == worker["session"]
                    and r.get("pane") == worker.get("pane")), None)
        if row and isinstance(row.get("claude_pid"), int):
            registry_seen[wid] = row["claude_pid"], str(row.get("pid_started", ""))
        latest = next((snap["items"].get(i, {}) for i in reversed(worker.get("items", []))
                       if i in plan.items), {})
        starting_at = (_parse(latest.get("launched", ""))
                       if latest.get("worker") == "starting" else None)
        registry_proofs[wid] = _registry_loss(
            repo, worker["session"], worker.get("pane", ""), worker.get("engine", "claude"),
            None if live is None else worker["session"] in live, world,
            worker.get("coord_pid"), worker.get("coord_start", ""),
            starting_at=starting_at, now=now,
            grace=dt.timedelta(minutes=cfg.launch_grace_minutes))

    target_probes: dict[str, tuple[dict[str, Any], Any]] = {}
    for iid, it in plan.items.items():
        target = snap["items"].get(iid, {}).get("wait_target")
        if (sts[iid] not in graph.ACTIVE + graph.PARKED or not target or
                (target.get("changed") and target.get("kind") == "file")):
            continue
        kind = target.get("kind")
        if kind == "file":
            reading = _file_fingerprint(target["value"])
        elif kind in ("ask", "asks") and it.repo:
            if it.repo not in ask_queues:
                ask_queues[it.repo] = world.coord.open_asks(it.repo)
            reading = ask_queues[it.repo]
        else:
            continue
        target_probes[iid] = dict(target), reading

    pin_values: dict[str, str | None] = {}
    for name, pin in (plan.pins.items() if oracles_due else ()):
        cwd = pin.repo if pin.repo and Path(pin.repo).is_dir() else str(plan_dir)
        try:
            rc, out = world.oracle_run(["sh", "-c", pin.cmd], cwd, oracles.CMD_TIMEOUT)
            pin_values[name] = out.strip() if rc == 0 and out.strip() else None
        except Exception:  # noqa: BLE001 -- any failure to run is "could not look"
            pin_values[name] = None

    pr_reads = None
    if oracles_due and (prwatch.due(snap, cfg.pr_watch_minutes, now)
                        or prwatch.unread(plan, snap, sts)):
        pr_reads = prwatch.read_all(plan, snap, sts, world.oracle_run, str(plan_dir))

    idle_proofs = _idle_worker_proofs(plan, snap, world, now)
    budget_readings = (plan_budget_readings(plan, snap, cfg, _budget_readings(cfg, world))
                       if cfg.budgets else {})

    changes: list[str] = []
    messages: list[tuple[str, str]] = []
    with store.transaction(plan_dir) as doc:
        # An oracle can take a minute while a person edits plan.toml. Do not consume file
        # reports or commit results from the old plan; the next watcher pass loads it again.
        if plan.source_hash is not None and _plan_current(plan) is not True:
            return {"changes": [], "rounds": [], "budget_readings": {}, "plan_changed": True}
        _promote_pending_worktrees(doc, worktree_proofs)
        for iid, (line, last, target) in prior_wait_targets.items():
            rec = _rec(doc, iid)
            if (graph.states(plan, doc)[iid] in graph.ACTIVE + graph.PARKED and
                    rec.get("waiting") == line and rec.get("last_report") == last and
                    not rec.get("wait_target")):
                _initial_ask_change(iid, target)
                rec["wait_target"] = target
        for iid, (worktree, path, start, old_id, old_digest, read, pending) in file_reports.items():
            rec = _rec(doc, iid)
            if (graph.states(plan, doc)[iid] not in graph.ACTIVE or
                    rec.get("worktree") != worktree or
                    (rec.get("report_offset", 0) if rec.get("report_path", path) == path else 0) != start or
                    (rec.get("report_identity") if rec.get("report_path", path) == path else None) != old_id or
                    (rec.get("report_digest", "") if rec.get("report_path", path) == path else "") != old_digest):
                continue
            if rec.get("report_path") != path:
                rec["report_path"] = path
                rec["report_offset"] = 0
                rec.pop("report_identity", None)
                rec.pop("report_digest", None)
                rec.pop("report_file_errors", None)
            if read is None:
                rec["report_read_error"] = f"{path}: cannot read reports from byte {start}; inspect the file"
                continue
            rec.pop("report_read_error", None)
            if read.identity is not None:
                rec["report_identity"] = list(read.identity)
            consumed = rec.get("report_offset", 0)
            if read.restarted:
                consumed = 0
                rec["report_offset"] = consumed
                _event(plan_dir, now, iid, "report_file_restart", path=path)
            for end, raw, parsed, verdict, target in pending:
                if parsed is None:
                    reason = f"{path}: malformed report at byte {consumed}: {raw[:100]!r}"
                    rec.setdefault("report_file_errors", []).append(reason)
                    _event(plan_dir, now, iid, "report_file_error", detail=reason)
                else:
                    when, state, line = parsed
                    try:
                        discoveries.copy(plan_dir, iid, worktree, rec)
                    except discoveries.DiscoveryError as e:
                        rec["discovery_read_error"] = str(e)
                        break  # keep this report line for a later pulse
                    rec.pop("discovery_read_error", None)
                    try:
                        outcome = _apply_report(plan, plan_dir, doc, iid, state, line, when,
                                                verdict, target=target, world=world)
                    except ParkedReportError as e:
                        reason = f"{path}: refused report at byte {consumed}: {e}"
                        rec.setdefault("report_file_errors", []).append(reason)
                        _event(plan_dir, now, iid, "report_file_error", detail=reason)
                    else:
                        changes.append(f"{outcome}: {line}" if state in ("review", "done") + FLAGS
                                       else outcome)
                        if state in ("review", "done") + FLAGS:
                            messages.append((outcome, line))
                consumed = end
                rec["report_offset"] = consumed
            if read.identity is not None:
                rec["report_digest"] = hashlib.sha256(read.data[:consumed]).hexdigest()
        for iid, (old, reading) in target_probes.items():
            rec = _rec(doc, iid)
            if (graph.states(plan, doc)[iid] not in graph.ACTIVE + graph.PARKED or
                    rec.get("wait_target") != old or not rec.get("waiting") or reading is None):
                continue
            target = rec["wait_target"]
            if target["kind"] == "file":
                value = target["value"]
                moved = reading != target["fingerprint"]
                line = f"{iid}: {value} changed since it reported waiting on it; tell it to resume"
            else:
                ids = _ask_target_ids(target)
                seen = _ask_target_seen(target)
                closed = sorted(seen - reading)
                still_open = set(ids) & reading
                target["observed_open"] = (ids[0] in still_open if target["kind"] == "ask"
                                           else sorted(still_open))
                moved = bool(closed)
                value = ", ".join(closed)
                line = (f"{iid}: ask{'s' if len(closed) > 1 else ''} {value} closed since it "
                        "reported waiting on it; tell it to resume")
            if moved:
                target["changed"] = True
                target["changed_at"] = _iso(now)
                target["change_line"] = line
                changes.append(line)
                _event(plan_dir, now, iid, "wait_target_changed", target=value)
        for iid, v in verdicts.items():
            rec = _rec(doc, iid)
            prev = rec.get("oracle", {}).get("ok")
            rec["oracle"] = {"ok": v.ok, "detail": v.detail, "checked": _iso(now)}
            if v.ok is True and rec.get("state") not in graph.FINAL and not rec.get("reopened"):
                rec["state"] = "done"
                _clear_flags(rec)
                changes.append(f"{iid} done: {v.detail}" + _ripple(plan, doc, iid, world))
                _event(plan_dir, now, iid, "oracle", ok=True, detail=v.detail,
                       oracle=list(plan.items[iid].oracle))
            elif v.ok != prev:
                _event(plan_dir, now, iid, "oracle", ok=v.ok, detail=v.detail)

        sts = graph.states(plan, doc)
        grace = dt.timedelta(minutes=cfg.launch_grace_minutes)
        for iid, it in plan.items.items():
            rec = doc["items"].get(iid, {})
            if sts[iid] not in graph.ACTIVE or not (rec.get("session") or rec.get("pane")
                                                    or rec.get("wid")):
                continue
            if retired_named_wait(doc, rec):
                continue
            worker = _liveness(rec, live_by_repo.get(it.repo) if rec.get("session") else None,
                               world, now, grace)
            proof_worker = snap.get("workers", {}).get(rec.get("wid", ""), {})
            if (registry_proofs.get(rec.get("wid", "")) and
                    (rec.get("session"), rec.get("pane")) ==
                    (proof_worker.get("session"), proof_worker.get("pane"))):
                worker = "live"
            if worker != rec.get("worker"):
                if worker == "dead":
                    changes.append(f"{iid} worker gone")
                _event(plan_dir, now, iid, "worker", worker=worker)
            rec["worker"] = worker
            if rec.get("wid") in doc.get("workers", {}):
                doc["workers"][rec["wid"]]["worker"] = worker

        _check_idle_workers(plan, plan_dir, doc, idle_proofs, now)
        for wid, command in registry_proofs.items():
            worker = doc.get("workers", {}).get(wid)
            old = snap.get("workers", {}).get(wid, {})
            if not worker or _worker_identity(worker) != _worker_identity(old):
                continue
            if wid in registry_unreadable:
                continue  # an unreadable board cannot prove the registration was restored
            if wid in registry_seen:
                worker["coord_pid"], worker["coord_start"] = registry_seen[wid]
            if command and worker.get("registry_loss") != command:
                changes.append(f"worker {wid} missing from session-coord; {_repair_action(command)}")
            if command:
                worker["registry_loss"] = command
                if worker.get("worker") != "parked":
                    worker["worker"] = "live"
            else:
                worker.pop("registry_loss", None)

        changes += _pins(plan, plan_dir, doc, pin_values, now)
        pr_owed: list[tuple[str, str, str, str]] = []
        if pr_reads is not None:
            pr_changes, pr_owed = _apply_prs(plan_dir, doc, pr_reads, cfg, now)
            changes += pr_changes
        _ready_since(plan, doc, graph.states(plan, doc), now)
        _record_nags(plan, plan_dir, doc, now)
        if cfg.escalate == "session-coord":
            changes += _escalate(plan, plan_dir, doc, sts, world, now)
        _quiet_panes(plan, doc, sts, world, cfg, now)
        if cfg.admission and admission_can_block(plan, doc, cfg):
            ok, why = admit(cfg, world)
            doc["admission"] = {"ok": ok, "why": why, "at": _iso(now)}
        else:
            doc.pop("admission", None)
        if cfg.budgets:
            changes += _budget_episode(plan, plan_dir, doc, cfg, world, now, budget_readings,
                                       admit_reading=admit_reading, admit_checked=True)
        _record_launch_holds(plan, plan_dir, doc, cfg, budget_readings, now)
        changes += _leftovers(plan, plan_dir, doc, graph.states(plan, doc), cfg, world, now)
        pm = dict(doc.get("pm", {}))
    if notify_reports:
        for outcome, line in messages:
            _message_pm(pm, world, plan.name, outcome, line)
    if pr_owed and cfg.pr_tell_workers:
        _tell_pr_news(plan, plan_dir, world, pr_owed)
    deliver_resume_messages(plan, plan_dir, world)
    doorbell_pass(plan, plan_dir, world)
    parked = park_due(plan, plan_dir, cfg, world)
    if notify_parks:
        for change in parked:
            _message_pm(pm, world, plan.name, change, change.partition(": ")[2])
    changes += parked
    return {"changes": changes, "rounds": wait_rounds(plan, plan_dir, world, ask_queues),
            "budget_readings": budget_readings, "admit_reading": admit_reading}


# --- wait rounds --------------------------------------------------------------------------

ROUND_CAP_DAYS = 14.0   # the backoff ceiling for an item with no nag_after of its own


def _ask_change_cooldown(target: dict[str, Any], now: dt.datetime, minutes: float) -> bool:
    changed = _parse(target.get("changed_at", ""))
    return changed is not None and now < changed + dt.timedelta(minutes=minutes)


def _age(minutes: float) -> str:
    m = int(minutes)
    return f"{m}m" if m < 120 else f"{m // 60}h" if m < 48 * 60 else f"{m // 1440}d"


def waits(plan: Plan, doc: dict[str, Any], now: dt.datetime) -> list[dict[str, Any]]:
    """Every worker waiting on something, oldest first: reported, stuck, quiet or parked.

    A quiet pane counts only with proof that its process tree was idle as well (park-idle's
    sample: no process beyond the shell and the engine, CPU unchanged). A quiet pane over a
    busy tree is a worker waiting on CI or a merge tool, which is not a question for anyone,
    and a pane whose tree could not be read is not proof of anything.
    """
    sts = graph.states(plan, doc)
    out = []
    for iid in plan.items:
        rec = doc.get("items", {}).get(iid, {})
        st = sts[iid]
        flag = "stuck" if rec.get("stuck") else "waiting" if rec.get("waiting") else ""
        since: dt.datetime | None = None
        parked = st in graph.PARKED
        if parked:
            info = rec.get("parked", {})
            if info.get("prior_state") == "review" and not flag:
                continue  # maintainer review is not a worker waiting for the PM
            kind = flag or "quiet"
            since = (_parse(info.get("wait_since", "")) or _parse(rec.get("last_report", ""))
                     or _parse(info.get("at", "")))
            line = (rec.get(flag) if flag else
                    info.get("quote") or rec.get("pane_quote") or info.get("reason", ""))
        elif st in graph.ACTIVE and flag:
            kind, since, line = flag, _parse(rec.get("last_report", "")), rec[flag]
        elif st == "review" and rec.get("review_unread_since") and rec.get("pane"):
            kind, since = "quiet", _parse(rec["review_unread_since"])
            line = "unread mail at idle review prompt"
        elif st == "running" and rec.get("pane") and rec.get("worker") != "dead":
            if rec.get("pane_shells_running"):
                continue
            sample = rec.get("park_sample", {})
            activity = rec.get("pane_activity")
            idle = _parse(sample.get("since", ""))
            last = _parse(rec.get("last_report", ""))
            if (activity is None or idle is None or len(sample.get("cpu", {})) > 2
                    or sample.get("last_report") != rec.get("last_report")):
                continue
            quiet = dt.datetime.fromtimestamp(activity, dt.timezone.utc).replace(microsecond=0)
            kind, since = "quiet", max(t for t in (quiet, idle, last) if t)
            line = rec.get("pane_quote") or "pane quiet"
        else:
            continue
        if since is None:
            continue
        on_pm = bool(flag == "waiting" and rec.get("wait_target", {}).get("kind") == "pm")
        out.append({"item": iid, "state": kind, "parked": parked, "since": since, "on_pm": on_pm,
                    "minutes": max((now - since).total_seconds() / 60, 0.0), "line": line,
                    "tail": rec.get("parked", {}).get("tail") if parked else None})
    out.sort(key=lambda w: (w["since"], w["item"]))
    return out


def wait_rounds(plan: Plan, plan_dir: Path, world: World,
                ask_queues: dict[str, set[str] | None] | None = None) -> list[str]:
    """Wake the PM about each worker that has waited `wait_rounds_minutes`, once per round.

    A round is one line per worker -- item, state, minutes waited, the line it is waiting on --
    and the last lines of its pane, so the PM can answer without opening the window or reading
    the transcript. The same wait comes round again only after doubling backoff, capped at the
    item's nag_after (or 14 days); a fresh report starts a new wait. The pane is captured
    outside the lock, and a round is recorded only if the wait it describes is still the one on
    disk.
    """
    threshold = plan.wait_rounds_minutes
    now = world.now()
    snap = store.read(plan_dir)
    due: dict[str, dict[str, Any]] = {}
    if ask_queues is None:
        ask_queues = {}
    for w in waits(plan, snap, now) if threshold > 0 else ():
        if w["on_pm"]:
            continue  # queued by the PM itself: a round would only remind it of its own queue
        iid = w["item"]
        rec = snap["items"][iid]
        target = rec.get("wait_target", {})
        if w["state"] == "waiting" and _ask_target_ids(target):
            if _ask_change_cooldown(target, now, threshold):
                continue  # target-change attention is already owed to the PM
            repo = plan.items[iid].repo
            if repo not in ask_queues:
                ask_queues[repo] = world.coord.open_asks(repo)
            opened = ask_queues[repo]
            if opened is not None and set(_ask_target_ids(target)) <= opened:
                continue
        r = rec.get("round", {})
        if r.get("since") == _iso(w["since"]) and r.get("state") == w["state"]:
            nxt = _parse(r.get("next", ""))
            if nxt is None or now < nxt:
                continue
        elif w["minutes"] < threshold:
            continue
        if not w["parked"]:
            # An adopted or registered worker can report waiting with no pane on record.
            pane = rec.get("pane")
            capture = world.pane_capture(pane) if pane else None
            if w["state"] == "quiet" and capture is not None and pane_mod.background_shells_running(capture):
                continue
            w["tail"] = pane_mod.tail(capture) if capture is not None else None
        due[iid] = w
    blocks = []
    with store.transaction(plan_dir) as doc:
        current = {w["item"]: w for w in (waits(plan, doc, now) if threshold > 0 else ())}
        for iid, rec in doc.get("items", {}).items():
            if iid not in current:
                rec.pop("round", None)
        for iid, w in due.items():
            cur = current.get(iid)
            if cur is None or cur["since"] != w["since"] or cur["state"] != w["state"]:
                continue
            rec = doc["items"][iid]
            target = rec.get("wait_target", {})
            if w["state"] == "waiting" and _ask_target_ids(target):
                if _ask_change_cooldown(target, now, threshold):
                    continue
                opened = ask_queues.get(plan.items[iid].repo)
                if opened is not None and set(_ask_target_ids(target)) <= opened:
                    continue
            old = rec.get("round", {})
            same = old.get("since") == _iso(w["since"]) and old.get("state") == w["state"]
            count = old.get("count", 0) + 1 if same else 1
            cap = (plan.items[iid].nag_after_days or ROUND_CAP_DAYS) * 1440
            interval = min(threshold * 2 ** count, cap)
            rec["round"] = {"since": _iso(w["since"]), "state": w["state"], "count": count,
                            "at": _iso(now), "next": _iso(now + dt.timedelta(minutes=interval))}
            state = f"parked, {w['state']}" if w["parked"] else w["state"]
            head = (f"{iid}: {state} {_age(w['minutes'])}, "
                    f"\"{' '.join(str(w['line']).split())[:160]}\"")
            if rec.get("last_line") and rec.get("last_line") != w["line"]:
                head += f"; last report \"{' '.join(rec['last_line'].split())[:120]}\""
            tail = w["tail"]
            body = ([f"    | {line}" for line in tail] if tail else
                    ["    | (pane: could not capture)"] if tail is None else
                    ["    | (pane: nothing visible)"])
            blocks.append("\n".join([head] + body))
            _event(plan_dir, now, iid, "wait_round", state=w["state"], since=_iso(w["since"]),
                   count=count)
    return blocks


def _apply_prs(plan_dir: Path, doc: dict[str, Any], reads: dict[str, Any], cfg: Config,
               now: dt.datetime) -> tuple[list[str], list[tuple[str, str, str, str]]]:
    lines, events, owed = prwatch.apply(doc, reads, now, cfg.pr_stale_days, _iso(now))
    for iid, line in events:
        _event(plan_dir, now, iid, "pr", line=line)
    return lines, owed


def pr_check(plan: Plan, plan_dir: Path, cfg: Config, world: World) -> list[str]:
    """Read every watched PR now, without the rest of a pulse."""
    now = world.now()
    snap = store.read(plan_dir)
    reads = prwatch.read_all(plan, snap, graph.states(plan, snap), world.oracle_run, str(plan_dir))
    with store.transaction(plan_dir) as doc:
        lines, owed = _apply_prs(plan_dir, doc, reads, cfg, now)
    if owed and cfg.pr_tell_workers:
        _tell_pr_news(plan, plan_dir, world, owed)
    return lines


def _tell_pr_news(plan: Plan, plan_dir: Path, world: World,
                  owed: list[tuple[str, str, str, str]]) -> None:
    """Tell each live worker the PR news it has not yet been told. A worker that cannot be told
    keeps the news owed: the board says `tell its worker`, and the next pass tries again."""
    by_item: dict[str, list[tuple[str, str, str, str]]] = {}
    for entry in owed:
        by_item.setdefault(entry[1], []).append(entry)
    doc = store.read(plan_dir)
    told: list[tuple[str, str, str, str]] = []
    for iid, entries in by_item.items():
        rec = doc.get("items", {}).get(iid, {})
        if iid not in plan.items or plan.items[iid].kind != "build" or rec.get("worker") != "live":
            continue
        refs: dict[str, list[str]] = {}
        for r, _i, _at, line in entries:
            refs.setdefault(r, []).append(line)
        text = "zamu: your pull request changed. " + " ".join(
            f"{r}: {'; '.join(ls)}." for r, ls in refs.items()) + (
            " Read it (gh pr view <n> -R <owner/repo> --comments), act on what is yours to act on, "
            "and report what you did with `zamu report`.")
        try:
            tell(plan, plan_dir, world, iid, text)
        except EngineError as e:
            with store.locked(plan_dir):
                _event(plan_dir, world.now(), iid, "pr_tell_failed", why=str(e)[:160])
            continue
        told += entries
    if told:
        with store.transaction(plan_dir) as doc:
            prwatch.mark_told(doc, told)


def pr_ack(plan: Plan, plan_dir: Path, world: World, target: str) -> str:
    """The PM has handled a PR change itself: take it off the board."""
    with store.transaction(plan_dir) as doc:
        n = prwatch.ack(doc, target)
    if not n:
        raise EngineError(f"nothing to acknowledge for {target!r}.")
    with store.locked(plan_dir):
        _event(plan_dir, world.now(), "", "pr_ack", target=target, count=n)
    return f"acknowledged {n} PR change{'s' if n != 1 else ''} for {target}"


def _liveness(rec: dict[str, Any], live: set[str] | None, world: World, now: dt.datetime,
              grace: dt.timedelta) -> str:
    """live, starting, dead or unknown, from whatever proof this worker's kind allows.

    - session-coord's board, for any worker with a Claude session id;
    - the recorded pane, for a worker zamu launched: its argv carries a token
      (`zamu-worker:<id>`) that disappears when the engine exits, so its absence is evidence;
    - for a worker someone else started with no session id (a Codex window), only whether its
      pane still exists;
    - a subagent has neither, and is `unknown` unless the PM reports for it.
    """
    sid, pane = rec.get("session", ""), rec.get("pane", "")
    if not sid and not pane:
        return "unknown"
    if not pane:
        in_pane = None
    elif rec.get("ours"):
        # zamu put the token in the argv, so its absence is evidence too.
        in_pane = world.pane_has_session(pane, rec.get("token") or sid)
    elif sid:
        # Someone else started it. Finding the session id in the pane's process tree proves it
        # live; not finding it proves nothing, because a hand-started claude's argv need not
        # carry its id. (Regression of 2026-10-12: three adopted workers whose pane process IS
        # claude were marked gone when this case was left out.)
        in_pane = True if world.pane_has_session(pane, sid) else None
    else:
        in_pane = world.pane_exists(pane)  # presence proves liveness, not ownership
    if (sid and live is not None and sid in live) or in_pane:
        return "live"
    if in_pane is None and (not sid or live is None):
        return "unknown"
    launched = _parse(rec.get("launched", ""))
    if launched and now - launched < grace:
        return "starting"
    return "dead"


def _engine_argv(cmd: str, engine: str) -> bool:
    """Recognize the native engine and its supported node launcher from a process command."""
    argv = cmd.split()
    if not argv:
        return False
    first = Path(argv[0]).name
    if first == engine:
        return True
    if engine == "claude" and first in ("node", "bun") and len(argv) > 1:
        script = argv[1].replace("\\", "/")
        return Path(script).name == "claude" or "/@anthropic-ai/claude-code/" in "/" + script
    return (engine == "codex" and first == "node" and len(argv) > 1
            and "/@openai/codex/bin/codex.js" in argv[1])


def _session_uuid(value: str) -> bool:
    try:
        return bool(value) and str(uuid.UUID(value)) == value.lower()
    except ValueError:
        return False


def _registry_loss(repo: str, sid: str, pane: str, engine: str,
                   registered: bool | None, world: World,
                   expected_pid: int | None = None, expected_start: str = "",
                   *, name: str = "", proof_token: str = "",
                   starting_at: dt.datetime | None = None,
                   now: dt.datetime | None = None,
                   grace: dt.timedelta = dt.timedelta(0)) -> str:
    """A repair instruction only when a missing board entry has a live engine in its pane."""
    if registered is not False or not pane or engine not in ("claude", "codex"):
        return ""
    if starting_at and now and now - starting_at < grace:
        return ""
    root = world.pane_pid(pane)
    ps = world.scan() if root is not None else None
    if root is None or ps is None:
        return ""
    children: dict[int, list[procs_mod.Proc]] = {}
    by_pid = {proc.pid: proc for proc in ps}
    for proc in ps:
        children.setdefault(proc.ppid, []).append(proc)
    queue = [root]
    seen: set[int] = set()
    found = None
    token = proof_token or sid
    while queue:
        current = queue.pop(0)
        if current in seen:
            continue
        seen.add(current)
        proc = by_pid.get(current)
        if proc and _engine_argv(proc.cmd, engine):
            if expected_pid is None or current == expected_pid:
                has_token = bool(token and (token in proc.cmd or token in (proc.environ or "")))
                if expected_pid is None or not expected_start.startswith("proc:"):
                    if has_token:
                        found = proc
                        break
                elif str(proc.start) == expected_start[5:]:
                    found = proc
                    break
        queue.extend(child.pid for child in children.get(current, []))
    if found is None:
        return ""
    if not sid:
        return f"session id unknown for pane {pane}; find it in that session before registering"
    args = [world.coord.binary, "register", "--repo", repo, "--session", sid,
            "--pane", pane, "--engine", engine, "--pid", str(found.pid)]
    if name:
        args += ["--name", name]
    return shlex.join(args)


def _repair_action(loss: str) -> str:
    return loss if loss.startswith("session id unknown") else f"run `{loss}` in its pane"


def _idle_worker_status(plan: Plan, w: dict[str, Any], world: World,
                        now: dt.datetime) -> str:
    """Ask the same liveness authorities for a worker after its last item has finished."""
    if w.get("worker") == "retired":
        return "retired"
    if w.get("worker") == "parked":
        return "parked"
    repo = next((plan.items[i].repo for i in w.get("items", []) if i in plan.items), "")
    repo = repo or (w.get("worktree", "") if w.get("items") or w.get("coord_pid") else "")
    live = world.coord.live_sessions(repo) if w.get("session") and repo else None
    if repo and _registry_loss(repo, w.get("session", ""), w.get("pane", ""),
                               w.get("engine", "claude"),
                               None if live is None else w["session"] in live, world,
                               w.get("coord_pid"), w.get("coord_start", "")):
        return "live"
    return _liveness(w, live, world, now, dt.timedelta(0))


def _worker_identity(w: dict[str, Any]) -> tuple:
    return (w.get("session"), w.get("pane"), w.get("token"), w.get("ours"),
            tuple(w.get("items", [])))


def _idle_worker_proofs(plan: Plan, doc: dict[str, Any], world: World,
                        now: dt.datetime) -> dict[str, tuple[tuple, str]]:
    return {wid: (_worker_identity(w), _idle_worker_status(plan, w, world, now))
            for wid, w in doc.get("workers", {}).items()
            if w.get("worker") not in ("retired", "parked")}


def _check_idle_workers(plan: Plan, plan_dir: Path, doc: dict[str, Any],
                        proofs: dict[str, tuple[tuple, str]], now: dt.datetime) -> None:
    sts = graph.states(plan, doc)
    for wid, w in doc.get("workers", {}).items():
        if w.get("worker") == "parked":
            continue
        if any(sts.get(i) in graph.ACTIVE for i in w.get("items", [])):
            continue
        proof = proofs.get(wid)
        if proof is None or proof[0] != _worker_identity(w):
            continue
        status = proof[1]
        if status == "unknown" and w.get("worker") == "dead":
            continue  # an unreadable probe is not evidence that a dead worker returned
        if status != w.get("worker"):
            w["worker"] = status
            _event(plan_dir, now, "", "worker", wid=wid, worker=status)


def refresh_idle_workers(plan: Plan, plan_dir: Path, world: World) -> None:
    """Refresh the registry before a read-only board or worker listing offers reuse."""
    now = world.now()
    proofs = _idle_worker_proofs(plan, store.read(plan_dir), world, now)
    with store.transaction(plan_dir) as doc:
        _check_idle_workers(plan, plan_dir, doc, proofs, now)


def _origin_commit(repo: str, branch: str, world: World) -> str | None:
    """Read origin's branch tip; None means git could not establish it."""
    try:
        rc, out, _ = world.run(["git", "-C", repo, "ls-remote", "--exit-code", "origin",
                                f"refs/heads/{branch}"])
    except (OSError, subprocess.TimeoutExpired):
        return None
    parts = out.strip().split()
    if rc != 0 or len(parts) != 2 or parts[1] != f"refs/heads/{branch}" \
            or not re.fullmatch(r"[0-9a-fA-F]{40,64}", parts[0]):
        return None
    return parts[0]


def _base_commits(it: Item, world: World) -> dict[str, dict[str, str]]:
    """Record each origin tip when a worker first takes an item."""
    out = {}
    for repo in it.repos:
        if not Path(repo).is_dir():
            continue
        try:
            branch = it.base or launch_mod.default_branch(repo, world.run)
        except (launch_mod.LaunchError, OSError, subprocess.TimeoutExpired):
            continue
        if commit := _origin_commit(repo, branch, world):
            out[repo] = {"branch": branch, "commit": commit}
    return out


def _worktree_base_commit(it: Item, worktree: str, world: World) -> dict[str, str] | None:
    """The common ancestor of the checked-out branch and its local origin base."""
    if not Path(worktree).is_dir():
        return None
    if _linked_worktree_branch(it.repo, worktree, world) != f"refs/heads/{it.topic}":
        return None
    try:
        branch = it.base or launch_mod.default_branch(it.repo, world.run)
        rc, out, _ = world.run(["git", "-C", worktree, "merge-base", "HEAD",
                                f"refs/remotes/origin/{branch}"])
    except (launch_mod.LaunchError, OSError, subprocess.TimeoutExpired):
        return None
    commit = out.strip()
    if rc != 0 or not re.fullmatch(r"[0-9a-fA-F]{40,64}", commit):
        return None
    return {"branch": branch, "commit": commit}


def _ripple(plan: Plan, doc: dict[str, Any], iid: str, world: World) -> str:
    """Name active siblings only where origin's branch tip changed since assignment."""
    mine = set(plan.items[iid].repos)
    if not mine:
        return ""
    sts = graph.states(plan, doc)
    hit = {}
    for o, it in plan.items.items():
        shared = mine & set(it.repos)
        if o == iid or not shared or sts[o] not in graph.ACTIVE:
            continue
        rec = doc["items"].get(o, {})
        moved = []
        for repo in sorted(shared):
            base = rec.get("bases", {}).get(repo, {})
            if not base.get("branch") or not base.get("commit"):
                continue
            commit = _origin_commit(repo, base["branch"], world)
            if commit is not None and commit != base["commit"]:
                moved.append(repo)
                base["commit"] = commit  # one notice per observed move
        if moved:
            hit[o] = moved
    if not hit:
        return ""
    where = sorted({r for rs in hit.values() for r in rs})
    return f"; base moved for {', '.join(hit)} in {', '.join(where)}"


def _pins(plan: Plan, plan_dir: Path, doc: dict[str, Any], values: dict[str, str | None],
          now: dt.datetime) -> list[str]:
    out = []
    pins = doc.setdefault("pins", {})
    for name, value in values.items():
        if value is None:
            continue  # could not look: keep the last value, never treat it as a move
        prev = pins.get(name, {}).get("value")
        if prev == value:
            pins[name]["checked"] = _iso(now)
            continue
        pins[name] = {"value": value, "since": _iso(now), "checked": _iso(now),
                      **({"previous": prev} if prev else {})}
        if prev is None:
            continue  # first sight is a baseline, not a move
        pin = plan.pins[name]
        frozen = pin.freeze is not None and now.date() > pin.freeze
        stale = []
        for iid, it in plan.items.items():
            rec = doc["items"].get(iid, {})
            if name in it.rests_on and graph.states(plan, doc)[iid] == "done":
                rec["stale"] = f"pin {name} moved {prev} -> {value} on {now.date()}"
                stale.append(iid)
        _event(plan_dir, now, "", "pin", pin=name, previous=prev, value=value, stale=stale,
               after_freeze=frozen)
        out.append(f"pin {name} moved {prev} -> {value}"
                   + (f" AFTER ITS FREEZE ({pin.freeze})" if frozen else "")
                   + (f"; evidence now stale for {', '.join(stale)} (`zamu verify <id>`)"
                      if stale else ""))
    return out


def _pin_snapshot(doc: dict[str, Any]) -> dict[str, str]:
    return {k: v.get("value", "") for k, v in doc.get("pins", {}).items()}


def _add_evidence(doc: dict[str, Any], rec: dict[str, Any], ref: str, by: str,
                  now: dt.datetime) -> None:
    rec.setdefault("evidence", []).append({"at": _iso(now), "ref": ref, "by": by,
                                           "pins": _pin_snapshot(doc)})


def trees(plan: Plan, doc: dict[str, Any], sts: dict[str, str]) -> dict[str, tuple[str, str]]:
    """Each recorded worker tree, mapped to (item, state). A tree that is a repo's main
    checkout is left out: everything run there is somebody's, not this worker's leftovers."""
    out = {}
    for iid, it in plan.items.items():
        wt = doc["items"].get(iid, {}).get("worktree", "")
        if wt and wt.rstrip("/") != it.repo.rstrip("/"):
            out[wt.rstrip("/")] = (iid, sts[iid])
    return out


def worker_identities(plan: Plan, plan_dir: Path, doc: dict[str, Any],
                      sts: dict[str, str]) -> dict[str, tuple[str, str, str]]:
    """Map explicit process tokens and session ids to their launching plan and item."""
    from . import config
    result = {}
    dirs = [plan_dir] + [config.plans_dir() / n for n in config.known_plans()
                         if (config.plans_dir() / n).resolve() != plan_dir.resolve()]
    for d in dirs:
        state = doc if d == plan_dir else store.read(d)
        for iid, rec in state.get("items", {}).items():
            w = state.get("workers", {}).get(rec.get("wid") or iid, {})
            status = w.get("worker") or rec.get("worker") or "unknown"
            for ident in (rec.get("session"), rec.get("token"), rec.get("wid")):
                if ident:
                    result[ident] = (plan.name if d == plan_dir else d.name, iid, status)
            if rec.get("session"):
                result[f"session:{rec['session']}"] = (plan.name if d == plan_dir else d.name,
                                                       iid, status)
    return result


def worker_process_owners(plan: Plan, plan_dir: Path, doc: dict[str, Any],
                          sts: dict[str, str], world: World) -> tuple[dict, dict]:
    """Pane roots and exact pid:start claims from registered workers in all known plans."""
    from . import config
    panes, claims = {}, {}
    dirs = [plan_dir] + [config.plans_dir() / n for n in config.known_plans()
                         if (config.plans_dir() / n).resolve() != plan_dir.resolve()]
    for d in dirs:
        state = doc if d == plan_dir else store.read(d)
        plan_name = plan.name if d == plan_dir else d.name
        for wid, w in state.get("workers", {}).items():
            item = next((i for i in w.get("items", []) if i in state.get("items", {})), "")
            status = w.get("worker", "unknown")
            identity = (plan_name, item, status)
            for key in w.get("claimed_pids", []):
                claims[key] = identity
            pane = w.get("pane")
            if status == "retired" or not pane:
                continue
            ident = w.get("token") or w.get("session")
            proof = (world.pane_has_session(pane, ident) if ident
                     else world.pane_exists(pane))
            if proof is not True:
                continue
            root = world.pane_pid(pane)
            if root is not None:
                panes[root] = (plan_name, item, "live")
    return panes, claims


def _sync_claimed_pids(doc: dict[str, Any], ps: list[procs_mod.Proc]) -> None:
    """Keep live exact claims and observed descendants while the plan lock is held."""
    workers = doc.get("workers", {})
    owners = {key: wid for wid, w in workers.items() for key in w.get("claimed_pids", [])}
    inherited = procs_mod.claim_roots(ps, owners)
    alive = {p.key for p in ps}
    for wid, w in workers.items():
        if "claimed_pids" not in w:
            continue
        kept = [key for key in w["claimed_pids"] if key in alive]
        kept_set = set(kept)
        for key, root in inherited.items():
            if owners[root] == wid and key not in kept_set:
                kept.append(key)
                kept_set.add(key)
        w["claimed_pids"] = kept


def _leftovers(plan: Plan, plan_dir: Path, doc: dict[str, Any], sts: dict[str, str], cfg: Config,
               world: World, now: dt.datetime) -> list[str]:
    ps = world.scan()
    if ps is None:
        return []  # could not look; keep the last findings rather than clearing them
    t = trees(plan, doc, sts)
    epoch = now.timestamp()
    roots = world.pane_pids()
    _sync_claimed_pids(doc, ps)
    pane_owners, claims = worker_process_owners(plan, plan_dir, doc, sts, world)
    claims.update({key: claims[root] for key, root in procs_mod.claim_roots(ps, claims).items()})
    found = procs_mod.analyse(ps, t, doc.get("procs", {}), epoch, cfg.idle_minutes,
                              own_pids=(os.getpid(),),
                              protected=None if roots is None else procs_mod.protected_pids(ps, roots),
                              identities=worker_identities(plan, plan_dir, doc, sts),
                              plan_name=plan.name, pane_owners=pane_owners, claims=claims)
    found = [f for f in found if f.owner_plan == plan.name]
    doc["procs"] = procs_mod.next_cpu_record(ps, doc.get("procs", {}), epoch, t, claims=claims)
    before = {f["key"] for f in doc.get("leftovers", [])}
    doc["leftovers"] = [{"key": f.proc.key, "pid": f.proc.pid, "item": f.item,
                         "why": list(f.why), "cwd": f.proc.cwd, "cmd": f.proc.cmd[:120],
                         "reapable": f.reapable} for f in found]
    new = [f for f in found if f.proc.key not in before]
    return [f"leftover pid {f.proc.pid} ({f.item or 'no item'}): {', '.join(f.why)}"
            for f in new]


def _quiet_panes(plan: Plan, doc: dict[str, Any], sts: dict[str, str], world: World,
                 cfg: Config, now: dt.datetime) -> None:
    for iid in plan.items:
        rec = doc["items"].get(iid, {})
        if sts[iid] == "running" and rec.get("pane") and rec.get("worker") != "dead":
            pane = rec["pane"]
            claude = rec.get("engine", "claude") == "claude"
            capture = world.pane_capture(pane) if claude else None
            if claude and capture is None and rec.get("trust_dialog"):
                rec["trust_dialog_unreadable"] = True
            elif capture is not None and claude:
                rec.pop("trust_dialog_unreadable", None)
                if pane_mod.trust_dialog(capture):
                    rec["trust_dialog"] = True
                else:
                    rec.pop("trust_dialog", None)
            t = world.pane_activity(pane)
            if t is not None:
                rec["pane_activity"] = t
            if t is not None and (now.timestamp() - t) / 60 >= cfg.pane_quiet_minutes:
                if not claude:
                    capture = world.pane_capture(pane)
                if capture is not None:
                    rec["pane_shells_running"] = pane_mod.background_shells_running(capture)
                if rec.get("pane_shells_running") or rec.get("trust_dialog"):
                    rec.pop("pane_quote", None)
                    continue
                quote = pane_mod.last_visible_line(capture) if capture is not None else None
                if quote:
                    rec["pane_quote"] = quote
                else:
                    rec.pop("pane_quote", None)
            else:
                rec.pop("pane_quote", None)


def _ready_since(plan: Plan, doc: dict[str, Any], sts: dict[str, str], now: dt.datetime) -> None:
    """When each item last became ready or active, so waits can be aged and nagged about."""
    for iid in plan.items:
        rec = doc["items"].get(iid)
        if sts[iid] in ("ready",) + graph.ACTIVE:
            if rec is None:
                rec = doc["items"][iid] = {}
            rec.setdefault("ready_since", _iso(now))
        elif rec is not None:
            rec.pop("ready_since", None)


def _record_nags(plan: Plan, plan_dir: Path, doc: dict[str, Any], now: dt.datetime) -> None:
    sts = graph.states(plan, doc)
    for iid, it in plan.items.items():
        rec = doc["items"].get(iid, {})
        since = rec.get("ready_since", "")
        if sts[iid] in graph.FINAL or not it.nag_after_days or not since:
            rec.pop("nagged_for", None)
        elif waited_days(doc, iid, now) > it.nag_after_days and rec.get("nagged_for") != since:
            rec["nagged_for"] = since
            _event(plan_dir, now, iid, "wait_nag", ready_since=since)


def _record_launch_holds(plan: Plan, plan_dir: Path, doc: dict[str, Any], cfg: Config,
                         readings: dict, now: dt.datetime) -> None:
    ready = set(graph.launchable(plan, graph.states(plan, doc)))
    wanted = set()
    if doc.get("admission", {}).get("ok") is False:
        load = engine_load(plan, doc)
        wanted.update((iid, "admission") for iid in ready
                      if any(e in cfg.engines and (e not in cfg.engine_caps or
                             load.get(e, 0) < cfg.engine_caps[e])
                             for e in plan.items[iid].engines))
    wanted.update((iid, "budget") for iid in budget_waiting(
        plan, doc, cfg, readings, ignore_admission=True))
    if plan.admit and admit_mod.held(admit_mod.for_plan(plan.admit, doc.get("admit"))):
        wanted.update((iid, "admit") for iid in ready)
    prior = {(iid, reason) for iid, reasons in doc.get("friction_holds", {}).items()
             for reason in reasons}
    for iid, reason in sorted(wanted - prior):
        _event(plan_dir, now, iid, "launch_hold", reason=reason, state="start")
    for iid, reason in sorted(prior - wanted):
        _event(plan_dir, now, iid, "launch_hold", reason=reason, state="end")
    holds: dict[str, list[str]] = {}
    for iid, reason in sorted(wanted):
        holds.setdefault(iid, []).append(reason)
    if holds:
        doc["friction_holds"] = holds
    else:
        doc.pop("friction_holds", None)


def budget_waiting(plan: Plan, doc: dict[str, Any], cfg: Config, readings: dict,
                   *, ignore_admission: bool = False) -> list[str]:
    """Items held by budget, with admission optionally ignored for friction accounting."""
    if not ignore_admission and doc.get("admission", {}).get("ok") is False:
        return []
    used, cap = slots(plan, doc, cfg)
    if used >= cap:
        return []
    load = engine_load(plan, doc)
    return [iid for iid in graph.launchable(plan, graph.states(plan, doc))
            if all(e in cfg.engines and e in cfg.budgets and
                   (e not in cfg.engine_caps or load.get(e, 0) < cfg.engine_caps[e]) and
                   readings.get(e, {}).get("verdict") == "not-now"
                   for e in plan.items[iid].engines)]


def _budget_episode(plan: Plan, plan_dir: Path, doc: dict[str, Any], cfg: Config,
                    world: World, now: dt.datetime, readings: dict,
                    *, admit_reading: dict | None = None,
                    admit_checked: bool = False) -> list[str]:
    waiting = budget_waiting(plan, doc, cfg, readings)
    episode = doc.setdefault("budget_episode", {})
    recovered = any(readings.get(e, {}).get("verdict") == "admit"
                    for iid in episode.get("waiting", []) if iid in plan.items
                    for e in plan.items[iid].engines)
    resets = [_parse(readings[e].get("data", {}).get("resets_at", ""))
              for iid in waiting for e in plan.items[iid].engines]
    earliest = min((r for r in resets if r and r > now), default=None)
    if recovered or (episode.get("reset") and _parse(episode["reset"])
                       and now >= _parse(episode["reset"])):
        if episode.get("since") or episode.get("ask"):
            doc["budget_episode"] = {"number": episode.get("number", 0) + 1}
        episode = doc["budget_episode"]
    item_since = episode.setdefault("item_since", {})
    states = graph.states(plan, doc)
    for iid in list(item_since):
        if states.get(iid) != "ready":
            item_since.pop(iid)
    if not waiting:
        return []
    episode["waiting"] = waiting
    episode.setdefault("since", _iso(now))
    for iid in waiting:
        item_since.setdefault(iid, _iso(now))
    prior_reset = _parse(episode.get("reset", ""))
    if earliest and (prior_reset is None or earliest < prior_reset):
        episode["reset"] = _iso(earliest)
    due = any((now - _parse(item_since[iid])).total_seconds() >= cfg.budget_ask_minutes * 60
              for iid in waiting)
    plan_admission = (admit_reading if admit_checked else
                      admit_mod.for_plan(plan.admit, doc.get("admit")))
    if (episode.get("ask") or not due or not plan.autolaunch or
            (plan.admit and (plan_admission is None or admit_mod.held(plan_admission)))):
        return []
    def figure(e: str) -> str:
        data = readings[e].get("data", {})
        shown = data.get("figure") or (f"{data['used_pct']}%" if data.get("used_pct") is not None
                                        else "not now")
        return f"{e}: {shown}" + (f", resets {data['resets_at']}" if data.get("resets_at") else "")

    figures = "; ".join(figure(e) for e in dict.fromkeys(
        e for iid in waiting for e in plan.items[iid].engines))
    items = "; ".join(f"{iid} ({', '.join(plan.items[iid].engines)})" for iid in waiting)
    text = (f"Plan {plan.name} waits for engine budget: {items}. {figures}. Choose whether to "
            f"{'wait until ' + earliest.isoformat() if earliest else 'wait for capacity'}, add an engine to "
            "these items, raise a probe threshold, or buy capacity.")
    episode["line"] = text
    if cfg.escalate == "none":
        episode["ask"] = "board"
        episode.pop("error", None)
        return []
    repo = doc.get("pm", {}).get("repo") or world.cwd()
    if not repo:
        return []
    tag = ask_tag(plan, f"budget-{episode.get('number', 0)}", "Q")
    ok, note = world.coord.ask_add(repo, tag, "Q", text)
    if ok:
        episode["ask"] = tag
        episode.pop("error", None)
        _event(plan_dir, now, "", "budget_escalate", tag=tag, repo=repo)
        return [f"budget trade-off escalated as {tag}"]
    episode["error"] = note
    return []  # the watcher pages from the saved error, so failed delivery remains owed


def _escalate(plan: Plan, plan_dir: Path, doc: dict[str, Any], sts: dict[str, str],
              world: World, now: dt.datetime) -> list[str]:
    """One ask per ready decision (Q), and per ready external item waiting on the user (A),
    recorded so that no restart files it twice. A decision with `ask_when` is held until then."""
    out = []
    repo = doc.get("pm", {}).get("repo") or world.cwd()
    if not repo:
        return []  # nowhere to file: no PM attached, and the caller has no project of its own
    for iid, it in plan.items.items():
        if sts[iid] != "ready":
            continue
        if it.kind == "decision":
            due, _cond = ask_due(plan, doc, it, sts, now)
            if not due:
                continue
            kind = "Q"
        elif it.kind == "external" and waits_on_user(it):
            kind = "A"
        else:
            continue
        rec = _rec(doc, iid)
        if rec.get("ask"):
            continue
        tag = ask_tag(plan, iid, kind)
        unblocks = [plan.items[d].title for d in plan.dependents(iid)]
        if kind == "Q":
            text = (f"Decision for plan '{plan.name}' -- {it.title}: "
                    f"{it.question or 'see the plan item for the options'}"
                    + (f" Answering unblocks: {'; '.join(unblocks)}." if unblocks else "")
                    + " Tell the project-manager session your answer and it will close the item.")
        else:
            text = (f"For plan '{plan.name}', please do this yourself: {it.title}."
                    + (f" {it.question}" if it.question else "")
                    + (f" Details: {it.brief}." if it.brief else "")
                    + (f" It unblocks: {'; '.join(unblocks)}." if unblocks else "")
                    + " zamu notices by itself when it is done; nothing to report back.")
        deps = [doc["items"].get(d, {}).get("ask") for d in it.depends_on]
        ok, note = world.coord.ask_add(repo, tag, kind, text, [d for d in deps if d])
        if ok:
            rec["ask"] = tag
            rec["ask_repo"] = repo
            out.append(f"{iid} escalated as {tag}")
            _event(plan_dir, now, iid, "escalate", tag=tag, repo=repo, note=note)
        else:
            rec["ask_error"] = note
            out.append(f"{iid} escalation failed: {note}")
    return out


# --- launch -------------------------------------------------------------------------------

def _busy(items: dict[str, Any], states: dict[str, str] | None = None) -> set[str]:
    """Worker ids holding a slot. A worker known to be dead holds none; unknown does. One
    worker carrying two items holds one slot."""
    busy = set()
    for iid, rec in items.items():
        st = states.get(iid) if states is not None else rec.get("state")
        if (st in graph.ACTIVE and (rec.get("session") or rec.get("pane") or rec.get("wid"))
                and rec.get("worker") not in ("dead", "retired", "parked")):
            busy.add(rec.get("wid") or iid)
    return busy


def engine_load(plan: Plan, doc: dict[str, Any]) -> dict[str, int]:
    """Live workers per engine across every plan: this plan's from `doc`, others' from disk."""
    from . import config
    counts: dict[str, int] = {}

    def add(items: dict[str, Any], engines: dict[str, str]) -> None:
        seen = set()
        for iid, rec in items.items():
            if (rec.get("state") in graph.ACTIVE and (rec.get("session") or rec.get("pane")
                                                       or rec.get("wid"))
                    and rec.get("worker") not in ("dead", "retired", "parked")):
                w = rec.get("wid") or iid
                if w not in seen:
                    seen.add(w)
                    e = rec.get("engine") or engines.get(iid, "claude")
                    counts[e] = counts.get(e, 0) + 1

    add(doc.get("items", {}), {i: it.engines[0] for i, it in plan.items.items()})
    here = plan.path.parent.resolve()
    root = config.plans_dir()
    if root.is_dir():
        for d in root.iterdir():
            try:
                if d.resolve() == here or not (d / "state.json").exists():
                    continue
                add(store.read(d).get("items", {}), {})
            except (OSError, store.StoreError):
                continue
    return counts


def engine_holders(plan: Plan, doc: dict[str, Any], name: str) -> list[str]:
    """The live item identities consuming one engine cap, including other plans."""
    from . import config
    holders = []

    def add(items, prefix):
        seen = set()
        for iid, rec in items.items():
            wid = rec.get('wid') or iid
            if (wid not in seen and rec.get('state') in graph.ACTIVE
                    and rec.get('worker') not in ('dead', 'parked')
                    and (rec.get('session') or rec.get('pane') or rec.get('wid'))
                    and rec.get('engine', plan.items[iid].engines[0] if not prefix and iid in plan.items else 'claude') == name):
                holders.append(prefix + iid)
                seen.add(wid)

    add(doc.get('items', {}), '')
    root = config.plans_dir()
    if root.is_dir():
        for path in root.iterdir():
            try:
                if path.resolve() != plan.path.parent.resolve():
                    add(store.read(path).get('items', {}), path.name + '/')
            except (OSError, store.StoreError):
                continue
    return holders


def busy_elsewhere(plan: Plan) -> dict[str, int]:
    """Live workers in every OTHER plan under the state root, by plan name.

    The cap is the machine's, so it has to be counted across plans. The first time two plans
    ran at once, the second PM's board said 0 of 4 while the first had 4 live, and `launch
    --ready --go` would have started four more (foreman-imbu, 2026-10-12). Other plans are read
    from their state alone, so a plan file mid-edit elsewhere cannot break this one. A state
    that cannot be read is counted as zero and named, never guessed at.
    """
    from . import config
    here = plan.path.parent.resolve()
    out: dict[str, int] = {}
    root = config.plans_dir()
    if not root.is_dir():
        return out
    for d in sorted(root.iterdir()):
        try:
            if d.resolve() == here or not (d / "plan.toml").exists():
                continue
            n = len(_busy(store.read(d).get("items", {})))
        except (OSError, store.StoreError):
            out[f"{d.name} (unreadable)"] = 0
            continue
        if n:
            out[d.name] = n
    return out


def slots(plan: Plan, doc: dict[str, Any], cfg: Config) -> tuple[int, int]:
    """(live workers counted against this plan's launches, the cap they are counted against).

    Both are machine-wide: workers in other plans count. A plan's own `max_workers` can only
    lower what this plan may run, so the cap returned is the tighter of the machine's and
    (other plans' workers + this plan's own limit).
    """
    own = len(_busy(doc["items"], graph.states(plan, doc)))
    others = sum(busy_elsewhere(plan).values())
    cap = cfg.max_workers
    if plan.max_workers:
        cap = min(cap, others + plan.max_workers)
    return own + others, cap


def admission_can_block(plan: Plan, doc: dict[str, Any], cfg: Config) -> bool:
    """A ready item has room under both the machine and its engine cap."""
    used, cap = slots(plan, doc, cfg)
    if used >= cap:
        return False
    load = engine_load(plan, doc) if cfg.engine_caps else {}
    return any(any(e in cfg.engines and (e not in cfg.engine_caps
                   or load.get(e, 0) < cfg.engine_caps[e]) for e in plan.items[i].engines)
               for i in graph.launchable(plan, graph.states(plan, doc)))


def _budget_readings(cfg: Config, world: World, *, force: bool = False,
                     names: tuple[str, ...] | None = None, locked: bool = False) -> dict:
    if not cfg.budgets:
        return {}
    return budgets.refresh(cfg, world.now(), world.budget_run or world.run,
                           force=force, names=names, locked=locked)


def plan_budget_readings(plan: Plan, doc: dict[str, Any], cfg: Config,
                         readings: dict) -> dict:
    """Keep only the budgets and Claude accounts unfinished build items may use."""
    sts = graph.states(plan, doc)
    wanted: set[str] = set()
    accounts: dict[str, set[str]] = {}
    unresolved: set[str] = set()
    for iid, it in plan.items.items():
        if it.kind != "build" or sts[iid] in graph.FINAL:
            continue
        rec = doc.get("items", {}).get(iid, {})
        engines = ((rec["engine"],) if sts[iid] in graph.ACTIVE + graph.PARKED
                   and rec.get("engine") else it.engines)
        for name in engines:
            if name not in cfg.budgets or name not in cfg.engines:
                continue
            wanted.add(name)
            if cfg.budgets[name] != budgets.CLAUDE_METER:
                continue
            launcher = cfg.engines[name][0] if cfg.engines[name] else ""
            worktree = rec.get("worktree") or f"{it.repo.rstrip('/')}/.worktrees/{it.topic}"
            account = (rec.get("claude_config_dir") if sts[iid] in graph.ACTIVE + graph.PARKED
                       else "")
            if not account:
                try:
                    account = _worker_config_dir(plan, doc, it, worktree,
                                                 Path(launcher).name == "claude-acct")
                except EngineError:
                    account = None
            if account is None:
                unresolved.add(name)
                continue
            label = Path(account or deps_mod.config_dir()).expanduser().name.lstrip(".")
            if label:
                accounts.setdefault(name, set()).add(label)
            else:
                unresolved.add(name)
    scoped = {}
    for name in cfg.budgets:
        if name not in wanted:
            continue
        reading = readings.get(name, {"verdict": "unknown", "data": {},
                                      "why": "no budget reading yet"})
        if cfg.budgets[name] == budgets.CLAUDE_METER:
            scoped[name] = ({"verdict": "unknown", "data": {"reason":
                              "could not identify a worker's Claude account"}}
                            if name in unresolved else
                            budgets.scope_claude(reading, accounts.get(name, set())))
        else:
            scoped[name] = reading
    return scoped


def _choose(it: Item, cfg: Config, load: dict[str, int], readings: dict) -> tuple[str | None, str]:
    return budgets.choice(it.engines, cfg, load, readings)


def admit(cfg: Config, world: World) -> tuple[bool | None, str]:
    """Ask the configured admission command whether the box can take one more worker.

    True admit; False not now, with the reason; None could not look -- the count cap alone
    then applies, and the reason says so. No command configured: True.
    """
    if not cfg.admission:
        return True, ""
    try:
        rc, out, err = world.run(list(cfg.admission))
    except (OSError, Exception) as e:  # noqa: BLE001 -- a missing command is "could not look"
        result = None, f"admission check could not run: {e}"
    else:
        text = (out or err).strip()
        if rc == 0:
            result = True, text
        elif rc == 75:
            result = False, text.removeprefix("not now: ")
        else:
            result = None, f"admission check failed (exit {rc}): {text}"
    world.box_admission = result
    return result


def plan_admit(plan: Plan, plan_dir: Path, world: World, *, force: bool = False) -> dict[str, Any]:
    """The plan's admit verdict now: {"verdict": admit|held|unknown, "reason", "until", ...}.

    No hook: admit, with nothing run or saved. A saved reading whose `until` has not passed is
    reused without running the hook, which is what `until` is for; otherwise the hook runs, at
    most once per World. `force` always runs it (`zamu admit`). The reading is saved in state so
    the board, the portfolio and the watcher's PM message read the same answer.
    """
    if not plan.admit:
        return {"verdict": "admit", "reason": ""}
    key = (str(plan_dir), plan.admit)
    if not force and key in world.admit_seen:
        return world.admit_seen[key]
    now = world.now()
    if not force:
        saved = admit_mod.for_plan(plan.admit, store.read(plan_dir).get("admit")) or {}
        until = _parse(saved.get("until", ""))
        if saved.get("verdict") in ("admit", "held") and until and now < until:
            world.admit_seen[key] = saved
            return saved
    reading = admit_mod.probe(plan.admit, plan.name, plan_dir, plan.admit_timeout,
                              world.admit_run or admit_mod.default_run, now)
    reading["argv"] = list(plan.admit)
    with store.transaction(plan_dir) as doc:
        prior = doc.get("admit")
        doc["admit"] = reading
        if prior is None or admit_mod.held(prior) != admit_mod.held(reading):
            _event(plan_dir, now, "", "admit", verdict=reading["verdict"],
                   reason=reading.get("reason", ""))
    world.admit_seen[key] = reading
    return reading


def recheck_expired_hold(plan: Plan, plan_dir: Path, world: World) -> None:
    """Ask the hook again once a saved hold's `until` has passed, so the PM hears whether the
    hold really ended from the hook itself, even when nothing in the plan wants to launch."""
    if not plan.admit:
        return
    saved = admit_mod.for_plan(plan.admit, store.read(plan_dir).get("admit"))
    until = _parse((saved or {}).get("until", ""))
    if admit_mod.held(saved) and until and world.now() >= until:
        plan_admit(plan, plan_dir, world)


def launch_wanted(plan: Plan, plan_dir: Path) -> bool:
    """Whether anything in the plan could start a worker now: a ready build item, a parked
    worker, or a worker owed PR news. Read from state only, so it costs nothing to ask."""
    doc = store.read(plan_dir)
    sts = graph.states(plan, doc)
    return (bool(graph.launchable(plan, sts)) or any(st == "parked" for st in sts.values())
            or bool(revive_for_prs(plan, plan_dir)))


def admit_holds(plan: Plan, plan_dir: Path, world: World) -> bool:
    """For the watcher: whether the plan's hook holds launches, asked only when one is wanted."""
    if not plan.admit or not launch_wanted(plan, plan_dir):
        return False
    return admit_mod.held(plan_admit(plan, plan_dir, world))


def prepare(plan: Plan, plan_dir: Path, cfg: Config, world: World, ids: list[str],
            relaunch: bool = False, parked: bool = False,
            unblocked: str = "") -> list[launch_mod.Launch]:
    """The launches that would happen for `ids`, refusing anything the rules forbid."""
    doc = store.read(plan_dir)
    sts = graph.states(plan, doc)
    used, cap = slots(plan, doc, cfg)
    if not relaunch:
        ok, why = admit(cfg, world)
        if ok is False:
            raise BusyError(f"the box is busy, so launches wait: {why}")
    names = tuple(dict.fromkeys(e for iid in ids if iid in plan.items
                                for e in plan.items[iid].engines))
    readings = (plan_budget_readings(plan, doc, cfg, _budget_readings(cfg, world, names=names))
                if not relaunch else {})
    load = engine_load(plan, doc)
    out = []
    for iid in ids:
        it = plan.items.get(iid)
        if it is None:
            raise EngineError(f"no item {iid!r} in plan {plan.name!r}.")
        if it.kind != "build":
            raise EngineError(f"{iid} is a {it.kind} item; only build items get a worker. "
                              + ("Decisions are the user's." if it.kind == "decision" else
                                 "External items wait on the world; zamu only polls them."))
        rec = doc["items"].get(iid, {})
        session = None
        changed = ""
        if parked:
            info = rec.get("parked", {})
            if (not info.get("session") or
                    not (sts[iid] == "parked" or
                         (rec.get("worker") == "parked" and sts[iid] in graph.ACTIVE))):
                raise EngineError(f"{iid} has no parked conversation to resume.")
            asks = info.get("asks", [])
            if not unblocked:
                if not asks:
                    raise EngineError(f"{iid} has no named asks; the PM must pass --unblocked WHY.")
                if not set(asks) <= set(info.get("asks_seen", [])):
                    raise EngineError(f"{iid}'s named asks were not observed open; pass --unblocked WHY after checking the wait.")
                open_asks = world.coord.open_asks(it.repo)
                if open_asks is None:
                    raise EngineError(f"could not read the ask queue for {iid}; pass --unblocked WHY after checking it.")
                held = set(asks) & open_asks
                if held:
                    raise EngineError(f"{iid} still waits on {', '.join(sorted(held))}.")
            changed = unblocked or f"asks {', '.join(asks)} are no longer open"
            session = info["session"]
            if used >= cap:
                raise EngineError(f"{used} of {cap} workers are live; {iid} waits for a slot.")
            used += 1
        elif relaunch:
            if sts[iid] not in graph.ACTIVE or not rec.get("session"):
                raise EngineError(f"{iid} has no worker to relaunch (state {sts[iid]}).")
            if rec.get("worker") not in ("dead",):
                raise EngineError(f"{iid}'s worker is {rec.get('worker', 'unchecked')}, not "
                                  "dead; relaunching would start a second worker. Run pulse.")
            session = rec["session"]
            changed = unblocked
        else:
            if sts[iid] != "ready":
                raise EngineError(f"{iid} is {sts[iid]}, not ready.")
            if used >= cap:
                raise EngineError(f"{used} of {cap} workers are live; {iid} waits for a slot.")
            used += 1
        selected = ((rec.get("engine") or it.engines[0]) if relaunch or parked else
                    _choose(it, cfg, load, readings)[0])
        if parked and selected:
            chosen, why = budgets.choice((selected,), cfg, load, readings)
            if chosen is None:
                raise BusyError(f"{iid} waits to resume: {why}")
        if not selected:
            _chosen, reason = _choose(it, cfg, load, readings)
            if len(it.engines) == 1 and it.engines[0] not in cfg.engines:
                raise EngineError(f"{iid} wants engine {it.engines[0]!r}, which config does not define; "
                                  f"known: {', '.join(sorted(cfg.engines))}. Add it under [engines].")
            caps = []
            for e in it.engines:
                ecap = cfg.engine_caps.get(e)
                if ecap is None or load.get(e, 0) < ecap:
                    continue
                holders = [h if "/" in h else f"{plan.name}/{h}"
                           for h in engine_holders(plan, doc, e)]
                caps.append(f"{e} cap {ecap} held by {', '.join(holders) or 'no worker (cap is zero)'}")
            if len(it.engines) == 1 and caps:
                raise EngineError(f"{iid} waits: {caps[0]} (or set engine = \"<another>\" on it).")
            raise EngineError(f"{iid} waits for an engine: {reason}"
                              + (f"; {'; '.join(caps)}" if caps else ""))
        if not relaunch:
            load[selected] = load.get(selected, 0) + 1
        kept = rec.get("worktree", "") if relaunch or parked else ""
        if parked and not launch_mod.worktree_exists(kept):
            raise EngineError(f"{iid}'s parked worktree {kept} is missing; refusing to recreate it.")
        if kept and not launch_mod.worktree_exists(kept):
            kept = ""
        wt = kept or f"{it.repo.rstrip('/')}/.worktrees/{it.topic}"
        exists = launch_mod.worktree_exists(wt)
        default = it.base or ("" if exists else launch_mod.default_branch(it.repo, world.run))
        if selected not in cfg.engines:
            raise EngineError(f"{iid} wants engine {selected!r}, which config does not define; "
                              f"known: {', '.join(sorted(cfg.engines))}. Add it under [engines].")
        if relaunch and selected != "claude":
            session = None  # only claude can resume a conversation; others start over
        # An older launch has no model fields: it started on the engine default and must
        # resume there even if the item acquired a tier while dead or parked.
        spec = (ModelSpec(rec.get("model", ""), rec.get("reasoning_effort", ""))
                if relaunch or parked else
                cfg.model_for(selected, it.tier, it.model))
        launcher = cfg.engines[selected][0] if cfg.engines[selected] else ""
        account = (rec.get("claude_config_dir") if session is not None else "") or _worker_config_dir(
            plan, doc, it, wt, Path(launcher).name == "claude-acct")
        if account is None:
            raise EngineError(f"could not read {wt}'s Claude account marker")
        ln = launch_mod.plan_launch(
            plan, it, tmux_session=cfg.tmux_session or world.tmux_session(),
            claude=cfg.engines[selected], engine=selected,
            default_branch=default, worktree_exists=exists,
            branch_exists=False if exists else launch_mod.branch_exists(it.repo, it.topic, world.run),
            session=session, worktree=kept, changed=changed, parked=parked,
            model=spec.model, reasoning_effort=spec.reasoning_effort,
            tier=rec.get("tier", "") if relaunch or parked else it.tier,
            config_dir=account)
        _require_workspace_trust(ln, world)
        out.append(ln)
    return out


def ready_to_resume(plan: Plan, plan_dir: Path, cfg: Config, world: World) -> list[str]:
    """Parked items whose named asks have all left the queue, subject to a free slot."""
    doc = store.read(plan_dir)
    used, cap = slots(plan, doc, cfg)
    if used >= cap:
        return []
    out = []
    for iid, it in plan.items.items():
        rec = doc.get("items", {}).get(iid, {})
        info = rec.get("parked", {})
        if (graph.states(plan, doc)[iid] != "parked" or not info.get("asks") or
                not set(info["asks"]) <= set(info.get("asks_seen", []))):
            continue
        asks = world.coord.open_asks(it.repo)
        if asks is not None and not set(rec["parked"]["asks"]) & asks:
            out.append(iid)
    return out[:max(cap - used, 0)]


def revive_for_prs(plan: Plan, plan_dir: Path) -> dict[str, list[tuple[str, str, str, str]]]:
    """Items whose parked or dead worker is owed PR news it should act on: item -> the news.

    Only under autolaunch (Daniel, 2026-11-30, Q-H8HG): the plan has already said the watcher
    may start its workers, and a reviewer waiting on a worker is work that is ready. Each piece
    of news restarts a given worker at most once.
    """
    if not plan.autolaunch:
        return {}
    doc = store.read(plan_dir)
    sts = graph.states(plan, doc)
    out: dict[str, list[tuple[str, str, str, str]]] = {}
    for entry in prwatch.owed(doc, prwatch.watched(plan, doc, sts), unrevived=True):
        iid = entry[1]
        rec = doc.get("items", {}).get(iid, {})
        if plan.items[iid].kind != "build":
            continue
        parked = sts[iid] == "parked" and rec.get("parked", {}).get("session")
        dead = sts[iid] in graph.ACTIVE and rec.get("worker") == "dead" and rec.get("session")
        if parked or dead:
            out.setdefault(iid, []).append(entry)
    return out


def revive(plan: Plan, plan_dir: Path, cfg: Config, world: World, iid: str,
           news: list[tuple[str, str, str, str]]) -> dict[str, str]:
    """Resume a parked worker, or relaunch a dead one, because its PR needs it. Uses the same
    slot, admission and budget checks as a fresh launch; BusyError means wait a tick."""
    doc = store.read(plan_dir)
    why = "the PR needs you: " + "; ".join(f"{r} {line}" for r, _i, _at, line in news)
    parked = graph.states(plan, doc)[iid] == "parked"
    try:
        (ln,) = prepare(plan, plan_dir, cfg, world, [iid], relaunch=not parked, parked=parked,
                        unblocked=why)
        got = commit_launch(plan, plan_dir, cfg, world, ln, gated=True)
    except BusyError:
        raise  # no slot, a busy box or a thin budget: try again next tick
    except (EngineError, ConfigError, launch_mod.LaunchError, OSError):
        # One attempt per piece of news: a lasting failure is reported once, not every tick.
        with store.transaction(plan_dir) as doc:
            prwatch.mark_revived(doc, news)
        raise
    with store.transaction(plan_dir) as doc:
        prwatch.mark_revived(doc, news)
    with store.locked(plan_dir):
        _event(plan_dir, world.now(), iid, "pr_revive", how="resumed" if parked else "relaunched",
               why=why[:160])
    return got


def ready_launch_plan(plan: Plan, plan_dir: Path, cfg: Config,
                      world: World | None = None, *, readings: dict | None = None,
                      box: tuple[bool | None, str] | None = None,
                      metered_this_pass: set[str] | None = None) -> tuple[list[str], dict[str, str]]:
    """Provisional launches and one current gate for each remaining ready build item."""
    doc = store.read(plan_dir)
    used, cap = slots(plan, doc, cfg)
    load = engine_load(plan, doc)
    ready = sorted(graph.launchable(plan, graph.states(plan, doc)),
                   key=lambda i: (_parse(doc['items'].get(i, {}).get('ready_since', ''))
                                  or dt.datetime.max.replace(tzinfo=dt.timezone.utc), i))
    if not ready:
        return [], {}
    if box is not None:
        box_ok, box_why = box
    elif cfg.admission:
        box_ok, box_why = (admit(cfg, world) if world is not None and used < cap
                           else (None, "admission not checked"))
    else:
        box_ok, box_why = True, ""
    if readings is None:
        raw = (_budget_readings(cfg, world) if world is not None and cfg.budgets
               else (budgets.read() or {}))
        readings = plan_budget_readings(plan, doc, cfg, raw)
    selected: list[str] = []
    planned_engines: dict[str, str] = {}
    reasons: dict[str, str] = {}
    metered: set[str] = set(metered_this_pass or ()) & cfg.budgets.keys()
    for iid in ready:
        it = plan.items[iid]
        if used >= cap:
            reasons[iid] = f"{used} of {cap} slots used"
            continue
        available = tuple(e for e in it.engines if e not in metered)
        chosen, why = _choose(it, cfg, load, readings)
        if chosen and chosen in metered:
            alternate, _ = budgets.choice(available, cfg, load, readings)
            if alternate:
                chosen = alternate
            else:
                reasons[iid] = f"{chosen} budget: one launch per pass"
                continue
        if not chosen:
            for name in it.engines:
                engine_cap = cfg.engine_caps.get(name)
                if engine_cap is None or load.get(name, 0) < engine_cap:
                    continue
                holders = engine_holders(plan, doc, name)
                holders += [other for other, selected_engine in planned_engines.items()
                            if selected_engine == name]
                why = why.replace(f"{name}: cap {engine_cap} reached",
                                  f"{name} cap {engine_cap} held by "
                                  + (", ".join(holders) if holders else "no worker (cap is zero)"))
            reasons[iid] = f"engine: {why}"
            continue
        try:
            cfg.model_for(chosen, it.tier, it.model)
        except ConfigError as e:
            reasons[iid] = str(e)
            continue
        if box_ok is False:
            reasons[iid] = box_why or "box admission refused"
            continue
        if cfg.admission and box_ok is True and selected:
            reasons[iid] = "box admission: one launch per pass"
            continue
        selected.append(iid)
        planned_engines[iid] = chosen
        used += 1
        load[chosen] = load.get(chosen, 0) + 1
        if chosen in cfg.budgets:
            metered.add(chosen)
    return selected, reasons


def ready_launch_reasons(plan: Plan, plan_dir: Path, cfg: Config,
                         world: World | None = None) -> dict[str, str]:
    return ready_launch_plan(plan, plan_dir, cfg, world)[1]


def ready_to_fill(plan: Plan, plan_dir: Path, cfg: Config,
                  world: World | None = None, *, all_candidates: bool = False) -> list[str]:
    """Ready build items that can be considered for this pass."""
    if all_candidates:
        # The global scheduler allocates one candidate at a time across plans. It rechecks
        # current slots and budgets after each launch, so do not reserve this plan's slots here.
        doc = store.read(plan_dir)
        used, cap = slots(plan, doc, cfg)
        if used >= cap:
            return []
        load = engine_load(plan, doc)
        raw = (_budget_readings(cfg, world) if world is not None and cfg.budgets
               else (budgets.read() or {}))
        readings = plan_budget_readings(plan, doc, cfg, raw)
        out = []
        for iid in graph.launchable(plan, graph.states(plan, doc)):
            chosen, _ = _choose(plan.items[iid], cfg, load, readings)
            if chosen:
                try:
                    cfg.model_for(chosen, plan.items[iid].tier, plan.items[iid].model)
                except ConfigError:
                    continue
                out.append(iid)
        if out and cfg.admission and world is not None and admit(cfg, world)[0] is False:
            return []
        return sorted(out, key=lambda i: (_parse(doc['items'].get(i, {}).get('ready_since', ''))
                                          or dt.datetime.max.replace(tzinfo=dt.timezone.utc), i))
    return ready_launch_plan(plan, plan_dir, cfg, world)[0]


def commit_launch(plan: Plan, plan_dir: Path, cfg: Config, world: World,
                  ln: launch_mod.Launch, gated: bool = False,
                  admit_override: str = "", resume_message: str = "") -> dict[str, str]:
    """Execute one launch and record it. The cap is re-checked under the lock.

    Every start and restart of a worker passes through here, so the plan's admit hook is asked
    here, before the machine lock is taken (the hook may take its whole timeout). A human-directed
    `admit_override` skips it and is logged with its reason and who gave it.
    """
    now = world.now()
    from . import config
    override = admit_override.strip()
    if plan.admit and not override:
        reading = plan_admit(plan, plan_dir, world)
        if admit_mod.held(reading):
            raise AdmitHeld(f"plan {plan.name}'s admit hook holds launches, so {ln.item} waits: "
                            f"{admit_mod.describe(reading)}. A launch the user directs can pass "
                            "--admit-override WHY.")
    # Read outside the locks: a dozen git calls. A resumed conversation still holds the skill
    # text it loaded before, so it keeps its old baseline (below).
    dep_base = (worker_dep_baseline(plan, world, ln.claude_config_dir)
                if ln.claude_config_dir else worker_dep_baseline(plan, world))
    # Two PMs launching at once could each see the last free slot. The machine lock makes the
    # check-then-launch atomic across plans; the plan lock below still guards this plan's state.
    with store.locked(config.home(), wait=120), store.locked(plan_dir):
        doc = store.read(plan_dir)
        used, cap = slots(plan, doc, cfg)
        parked_rec = doc.get("items", {}).get(ln.item, {})
        was_parked = (bool(parked_rec.get("parked", {}).get("session")) and
                      (parked_rec.get("state") == "parked" or
                       parked_rec.get("worker") == "parked"))
        if ln.parked and (not was_parked or
                          doc["items"][ln.item].get("parked", {}).get("session") != ln.session):
            raise EngineError(f"{ln.item}'s parked conversation changed; prepare resume again.")
        cur = doc.get("items", {}).get(ln.item, {})
        if gated and not was_parked and (cur.get("worker") != "dead"
                                         or cur.get("session") != ln.session):
            # Someone relaunched it between prepare and now; a second window would be two
            # workers on one branch. Nothing to do, and nothing worth waking anyone for.
            raise BusyError(f"{ln.item} is no longer a dead worker; not relaunching it.")
        # `gated`: a relaunch the watcher chose by itself takes a slot and passes the same
        # checks as a fresh launch; a PM's hand relaunch of a dead worker does not.
        if (not ln.resume or was_parked or gated) and used >= cap:
            raise (BusyError if gated else EngineError)(f"{used} of {cap} workers are live; {ln.item} waits for a slot.")
        engine = ln.engine if not ln.resume else (doc.get("items", {}).get(ln.item, {}).get("engine")
                                                  or ln.engine)
        if not ln.resume or was_parked or gated:
            readings = plan_budget_readings(
                plan, doc, cfg,
                _budget_readings(cfg, world, force=True, names=plan.items[ln.item].engines,
                                 locked=True))
            chosen, why = (budgets.choice((engine,), cfg, engine_load(plan, doc), readings)
                           if was_parked or gated else
                           _choose(plan.items[ln.item], cfg, engine_load(plan, doc), readings))
            if chosen != engine:
                raise BusyError(f"{ln.item} waits: engine choice changed ({why or chosen})")
        if was_parked or gated:
            ok, why = admit(cfg, world)
            if ok is False:
                raise BusyError(f"the box is busy, so {ln.item} waits to resume: {why}")
        _require_workspace_trust(ln, world)
        got = launch_mod.execute(ln, world.run)
        rec = _rec(doc, ln.item)
        if not ln.resume or not rec.get("bases"):
            it = plan.items[ln.item]
            bases = rec.setdefault("bases", {})
            if actual := _worktree_base_commit(it, ln.worktree, world):
                bases[it.repo] = actual
            for repo, base in _base_commits(it, world).items():
                bases.setdefault(repo, base)
        rec["engine"] = engine
        rec["tier"] = ln.tier
        rec["model"] = ln.model
        rec["reasoning_effort"] = ln.reasoning_effort
        rec["claude_config_dir"] = ln.claude_config_dir or str(deps_mod.config_dir())
        state = ("running" if was_parked and rec.get("parked", {}).get("prior_state") == "review" else
                 rec.get("parked", {}).get("prior_state", "running") if was_parked else
                 rec.get("state") if ln.resume or rec.get("state") in graph.ACTIVE else "running")
        rec.update({"state": state,
                    "session": ln.session if engine == "claude" else ln.token,
                    "pane": got.get("pane", ""), "ours": True, "wid": rec.get("wid") or ln.item,
                    "worktree": ln.worktree, "launched": _iso(now), "last_report": _iso(now),
                    "worker": "starting"})
        rec.pop("pane_activity", None)
        rec.pop("pane_quote", None)
        rec.pop("pane_shells_running", None)
        rec.pop("trust_dialog", None)
        rec.pop("trust_dialog_unreadable", None)
        if engine != "claude":
            rec["session"] = ""
            rec["token"] = ln.token
            if was_parked and engine == "codex":
                rec["codex_session"] = ln.session
        if was_parked:
            rec.pop("parked", None)
            rec.pop("park_sample", None)
            _clear_flags(rec)
            if resume_message.strip():
                rec["resume_message"] = resume_message
        registered = _register_worker(doc, rec["wid"], engine, rec.get("session", ""), rec["pane"],
                                      ln.worktree, ln.item, ours=True, token=ln.token)
        registered["worker"] = "starting"
        if registered.get("retired_at"):
            registered.pop("retired_at", None)
        rec["last_line"] = "relaunched" if ln.resume else "launched"
        if not ((ln.resume or was_parked) and rec.get("deps_base")):
            rec.pop("deps_told", None)
            if dep_base is None:
                rec.pop("deps_base", None)
            else:
                rec["deps_base"] = dep_base
        store.write(plan_dir, doc)
        _event(plan_dir, now, ln.item, "relaunch" if ln.resume else "launch",
               session=ln.session, pane=got.get("pane", ""), worktree=ln.worktree)
        if plan.admit and override:
            _event(plan_dir, now, ln.item, "admit_override", reason=override,
                   actor=user_name(), pane=world.pane())
    return got


def _register_worker(doc: dict[str, Any], wid: str, engine: str, session: str, pane: str,
                     worktree: str, item: str = "", ours: bool = False, token: str = "",
                     note: str = "") -> dict[str, Any]:
    w = doc.setdefault("workers", {}).setdefault(wid, {"items": []})
    if (w.get("session"), w.get("pane"), w.get("engine")) != (session, pane, engine):
        for field_name in ("coord_pid", "coord_start", "registry_loss"):
            w.pop(field_name, None)
    w.update({k: v for k, v in {"engine": engine, "session": session, "pane": pane,
                                "worktree": worktree, "note": note, "token": token}.items() if v})
    if ours:
        w["ours"] = True
    if item and item not in w["items"]:
        w["items"].append(item)
    return w


def worker_add(plan_dir: Path, world: World, wid: str, engine: str, session: str = "",
               pane: str = "", worktree: str = "", note: str = "") -> str:
    """Register an agent someone else started -- a Claude session, a Codex window, a subagent
    the PM runs -- so items can be assigned to it and zamu can watch what it can."""
    if not wid or not wid.replace("-", "").replace("_", "").replace(".", "").isalnum():
        raise EngineError(f"worker id {wid!r}: use letters, digits, '-', '_' and '.'.")
    with store.transaction(plan_dir) as doc:
        existing = doc.get("workers", {}).get(wid)
        if existing and existing.get("worker") == "retired":
            raise EngineError(f"worker {wid} is retired; register a new worker id.")
        _register_worker(doc, wid, engine, session, pane, worktree, note=note)
        _event(plan_dir, world.now(), "", "worker-add", wid=wid, engine=engine, session=session,
               pane=pane, worktree=worktree)
    proofs = ("session-coord's board" if session else "") + (" and " if session and pane else "") \
        + ("its pane" if pane else "")
    return f"worker {wid} ({engine}) registered; liveness from {proofs or 'reports only'}"


#: Directories whose every file a tool wrote: nobody puts work in them by hand.
_CACHES = {"__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache", ".hypothesis", ".zamu"}
#: Environments a tool builds, which hold its files only below a known top-level layout. A
#: file a person dropped at their top (`venv/notes.md`) is not regenerable, whatever the name.
_ENVS = {".venv": {"bin", "lib", "lib64", "include", "share", "Scripts", "Lib", "Include",
                   "pyvenv.cfg", ".gitignore", "CACHEDIR.TAG"},
         "venv": {"bin", "lib", "lib64", "include", "share", "Scripts", "Lib", "Include",
                  "pyvenv.cfg", ".gitignore", "CACHEDIR.TAG"},
         "node_modules": None, ".tox": None, ".nox": None}


def _regenerable(path: str, tree: str = "") -> bool:
    """An ignored path that a build or zamu itself recreates, so losing it costs nothing."""
    parts = [x for x in path.rstrip("/").split("/") if x]
    if tree:
        signature = b"Signature: 8a477f597d28d172789f06886806bc55"
        for i in range(1, len(parts) + 1):
            directory = Path(tree).joinpath(*parts[:i])
            tag = directory / "CACHEDIR.TAG"
            try:
                if not tag.is_symlink() and tag.is_file():
                    with tag.open("rb") as source:
                        if source.readline(256).rstrip(b"\r\n") == signature:
                            return True
            except OSError:
                pass
    if path.endswith((".pyc", ".pyo")) or any(x in _CACHES or x.endswith(".egg-info")
                                                for x in parts[:-1]):
        return True
    for i, x in enumerate(parts[:-1]):
        if x in _ENVS:
            layout = _ENVS[x]
            below = parts[i + 1]
            if layout is None:
                # node_modules/<pkg>/..., .tox/<env>/...: a file directly in the top is a stray.
                return len(parts) - i > 2
            return below in layout
    return parts[-1] == ".DS_Store"


def worker_park(plan: Plan, plan_dir: Path, world: World, wid: str) -> str:
    """Park a worker whose items are in review or blocked, keeping its conversation."""
    doc = store.read(plan_dir)
    worker = doc.get("workers", {}).get(wid)
    if worker is None:
        raise EngineError(f"no worker {wid!r} in plan {plan.name!r}.")
    sts = graph.states(plan, doc)
    active = [iid for iid in worker.get("items", []) if sts.get(iid) in graph.ACTIVE]
    review = [iid for iid in active if sts[iid] == "review"]
    midwork = [iid for iid in active if sts[iid] == "running" and
               not (doc["items"][iid].get("waiting") or doc["items"][iid].get("stuck"))]
    if not review or midwork:
        raise EngineError(f"worker {wid} needs an item in review and no running mid-work "
                          "items to park.")
    iid = review[0]
    changes = park_due(plan, plan_dir, Config(), world, force_review={iid}, only={iid},
                       companions=set(active) - {iid})
    if not changes:
        reason = store.read(plan_dir)["items"].get(iid, {}).get("park_refusal", "")
        raise EngineError(f"worker {wid} could not be parked safely"
                          + (f": {reason}" if reason else ": park check ended without evidence; "
                             "run zamu pulse and retry."))
    return changes[0]


def worker_repoint(plan: Plan, plan_dir: Path, world: World, wid: str,
                   worktree: str) -> str:
    """Re-point one live worker after its repository and linked tree move together."""
    if plan.source_hash is not None and _plan_current(plan) is not True:
        raise EngineError("plan.toml changed while recovering the worker; reload it and retry.")
    snap = store.read(plan_dir)
    worker = snap.get("workers", {}).get(wid)
    if worker is None:
        raise EngineError(f"no worker {wid!r} in plan {plan.name!r}.")
    old = worker.get("worktree", "")
    pane = worker.get("pane", "")
    identity = worker.get("token") or worker.get("session")
    if (not old or Path(old).exists() or not pane or not identity or
            worker.get("worker") in ("parked", "retired")):
        raise EngineError(f"worker {wid} needs a missing old worktree and a live, identified pane.")
    items = [iid for iid in worker.get("items", []) if iid in plan.items and
             snap.get("items", {}).get(iid, {}).get("worktree") == old]
    if not items:
        raise EngineError(f"worker {wid} has no item at its recorded worktree.")
    target = Path(worktree).expanduser().resolve()
    old_path = Path(old)
    current = plan.items[items[-1]]
    repo = Path(current.repo).resolve()
    if (old_path.parent.name != ".worktrees" or
            target != repo / ".worktrees" / old_path.name or
            not target.is_dir() or target == old_path):
        raise EngineError("new worktree must be the same named linked tree below the item's current repo; update plan.toml first.")
    if any(Path(plan.items[iid].repo).resolve() != repo for iid in items):
        raise EngineError("worker's items disagree on the moved repository; inspect them first.")
    rows = world.coord.board(str(repo))
    if rows is None:
        raise EngineError("session-coord registration could not be read; nothing changed.")
    matches = [row for row in rows if row.get("pane") == pane and
               (not worker.get("session") or row.get("session_id") == worker["session"])]
    if (len(matches) != 1 or matches[0].get("engine") not in
            (None, "", worker.get("engine")) or
            matches[0].get("workdir") != str(target)):
        raise EngineError("session-coord has no unique worker identity at the new worktree; register the worker there first.")
    if (world.pane_exists(pane) is not True or
            world.pane_has_session(pane, identity) is not True or
            world.pane_cwd(pane) != str(target)):
        raise EngineError("pane identity or current directory does not prove the moved worktree.")
    tree = _pane_tree(world, pane, world.scan())
    if not tree or not any(_engine_argv(proc.cmd, worker.get("engine", "")) and
                           Path(proc.path).resolve().is_relative_to(target) for proc in tree):
        raise EngineError("the pane's engine process is not working in the moved worktree.")
    try:
        rc, out, err = world.run(["git", "-C", str(repo), "worktree", "repair", str(target)])
    except (OSError, subprocess.SubprocessError) as exc:
        raise EngineError(f"could not repair moved Git worktree: {exc}") from exc
    if rc != 0:
        raise EngineError(f"could not repair moved Git worktree: {(err or out).strip()}")
    if _linked_worktree_branch(str(repo), str(target), world) != f"refs/heads/{current.topic}":
        raise EngineError(f"{target} is not the linked worktree for branch {current.topic}.")
    with store.transaction(plan_dir) as doc:
        if plan.source_hash is not None and _plan_current(plan) is not True:
            raise EngineError("plan.toml changed while recovering the worker; reload it and retry.")
        live = doc.get("workers", {}).get(wid)
        if (not live or _worker_identity(live) != _worker_identity(worker) or
                live.get("engine") != worker.get("engine") or
                live.get("worktree") != old or Path(old).exists() or
                any(doc.get("items", {}).get(iid, {}).get("worktree") != old for iid in items)):
            raise EngineError("worker identity or worktree changed during the check; retry.")
        live["worktree"] = str(target)
        live["worker"] = "live"
        live.pop("registry_loss", None)
        for iid in items:
            doc["items"][iid]["worktree"] = str(target)
            doc["items"][iid]["worker"] = "live"
        _event(plan_dir, world.now(), items[-1], "worker_repoint", wid=wid,
               old_worktree=old, worktree=str(target))
    return f"worker {wid} repointed to {target}; Git worktree repaired"


def worker_retire(plan: Plan, plan_dir: Path, world: World, wid: str,
                  keep_worktree: bool = False) -> str:
    """Close a worker's pane, including a named ask wait when its tree is kept."""
    def run(argv: list[str]) -> tuple[int, str, str]:
        try:
            return world.run(argv)
        except (OSError, subprocess.TimeoutExpired) as e:
            raise EngineError(f"could not run {' '.join(argv[:2])} while retiring {wid}: {e}") from None

    def checked_worker(doc: dict[str, Any]) -> dict[str, Any]:
        worker = doc.get("workers", {}).get(wid)
        if worker is None:
            raise EngineError(f"no worker {wid!r} in plan {plan.name!r}.")
        if worker.get("worker") == "retired":
            raise EngineError(f"worker {wid} is already retired.")
        sts = graph.states(plan, doc)
        active = [i for i in worker.get("items", []) if sts.get(i) in graph.ACTIVE + graph.PARKED]
        if active:
            named_waits = all((rec := doc.get("items", {}).get(i, {})).get("waiting") and
                              _ask_target_ids(rec.get("wait_target", {})) and
                              not rec["wait_target"].get("changed")
                              for i in active)
            if not named_waits:
                raise EngineError(f"worker {wid} has active item(s) {', '.join(active)}; finish them first.")
            if not keep_worktree:
                raise EngineError(f"worker {wid} waits on named asks; retire with --keep-worktree "
                                  "so its work survives the wait.")
        return worker

    def checked_tree(doc: dict[str, Any], tree: str, repo: str) -> str:
        if not tree or not Path(tree).exists() or keep_worktree:
            return ""
        if any(other != wid and Path(rec.get("worktree", "")).resolve() == Path(tree).resolve()
               for other, rec in doc.get("workers", {}).items()
               if rec.get("worktree") and rec.get("worker") != "retired"):
            raise EngineError(f"worker {wid}'s worktree is shared with another worker.")
        rc, out, err = run(["git", "-C", tree, "worktree", "list", "--porcelain"])
        if rc != 0 or f"worktree {Path(tree).resolve()}\n" not in out:
            raise EngineError(f"worker {wid}'s tree is not a linked git worktree: {err.strip()}")
        main = out.splitlines()[0].removeprefix("worktree ")
        if Path(tree).resolve() == Path(main).resolve() or (repo and Path(tree).resolve() == Path(repo).resolve()):
            raise EngineError(f"worker {wid}'s worktree is the main checkout; cannot remove it.")
        rc, out, err = run(["git", "-C", tree, "status", "--porcelain", "--untracked-files=all"])
        if rc != 0:
            raise EngineError(f"cannot inspect worker {wid}'s tree: {err.strip()}")
        if out.strip():
            raise EngineError(f"worker {wid}'s worktree is dirty; commit or clean it before retiring.")
        worker = doc["workers"][wid]
        current = next(((iid, doc.get("items", {}).get(iid, {}))
                        for iid in reversed(worker.get("items", []))
                        if doc.get("items", {}).get(iid, {}).get("worktree") == tree), None)
        if current:
            iid, rec = current
            copied = discoveries.copied(plan_dir, iid, tree, rec)
            if copied is None:
                raise EngineError(f"cannot inspect worker {wid}'s discoveries; "
                                  "not removing its worktree.")
            if not copied:
                raise EngineError(f"worker {wid}'s worktree has uncopied discoveries; "
                                  f"reconcile and report {iid} again to copy them to "
                                  f"{discoveries.path(plan_dir, iid)} before retiring.")
        else:
            copied = discoveries.copied(plan_dir, "", tree, {})
            if copied is None:
                raise EngineError(f"cannot inspect worker {wid}'s discoveries; "
                                  "not removing its worktree.")
            if not copied:
                raise EngineError(f"worker {wid}'s worktree has uncopied discoveries; "
                                  "move them to the plan directory before retiring.")
        # `git worktree remove` deletes ignored files without asking. On 2026-11-05 that
        # took a review synthesis and reports from a clean tree's `.ignored/`.
        rc, out, err = run(["git", "-C", tree, "status", "--porcelain", "--ignored",
                            "--untracked-files=all"])
        if rc != 0:
            raise EngineError(f"cannot inspect worker {wid}'s tree: {err.strip()}")
        kept = [line[3:] for line in out.splitlines()
                if line.startswith("!! ") and not _regenerable(line[3:], tree)
                and not line[3:].startswith(".zamu/discoveries")]
        if kept:
            shown = ", ".join(kept[:5]) + (f" and {len(kept) - 5} more" if len(kept) > 5 else "")
            raise EngineError(f"worker {wid}'s worktree holds ignored files that removing it "
                              f"would delete: {shown}. Move them out or delete them, then retire.")
        return main

    tree_removed = False
    window_closed = False
    with store.transaction(plan_dir) as doc:
        w = checked_worker(doc)
        tree = w.get("worktree", "")
        repo = next((plan.items[i].repo for i in w.get("items", []) if i in plan.items), "")
        main = checked_tree(doc, tree, repo)
        identity_record = {key: w.get(key) for key in ("worktree", "pane", "session", "token", "ours")}
        pane = w.get("pane", "")
        identity = (w.get("token") if w.get("ours") else "") or w.get("session", "")
        owned = world.pane_has_session(pane, identity) if pane and identity else None
        if tree and Path(tree).exists() and not keep_worktree and owned is not True:
            # Closing a proven window ends the session in it. Without that, nothing here would
            # end a session still working in the tree, so removing the tree pulls the floor from
            # under it -- a PM that registered itself as its own worker did exactly this.
            sid = w.get("session", "")
            if sid:
                live = world.coord.live_sessions(repo or main)
                if live is None:
                    raise EngineError(f"cannot tell whether worker {wid}'s session {sid[:8]} is still "
                                      "running (session-coord's board did not answer); not removing "
                                      "its worktree.")
                if sid in live:
                    raise EngineError(f"worker {wid}'s session {sid[:8]} is still running; end it, or "
                                      "move it out of the worktree, before retiring.")
        if tree and Path(tree).exists() and not keep_worktree:
            # Any process working in the tree loses its floor when the tree goes, except the
            # proven window's own, which closing the window ends anyway. An unreadable process
            # table proves nothing, so it refuses rather than reading as "nobody there".
            table = world.scan()
            if table is None:
                raise EngineError(f"cannot read the process table to check that nothing works "
                                  f"inside worker {wid}'s worktree; not removing it.")
            spared: set[int] = set()
            root = world.pane_pid(pane) if owned is True else None
            if root is not None:
                spared.add(root)
                grew = True
                while grew:
                    grew = False
                    for p in table:
                        if p.ppid in spared and p.pid not in spared:
                            spared.add(p.pid)
                            grew = True
            inside = [p for p in table if p.pid not in spared
                      and not procs_mod.is_ssh_controlmaster_mux(p)
                      and procs_mod.under(p.path, str(Path(tree).resolve()))]
            if inside:
                pids = ", ".join(f"{p.pid} ({p.cmd.split()[0] if p.cmd else '?'})" for p in inside[:5])
                raise EngineError(f"processes are working inside worker {wid}'s worktree: {pids}; "
                                  "end them or move them out before retiring.")
        if pane:
            if owned is True:
                rc, out, err = run(["tmux", "kill-window", "-t", pane])
                if rc != 0:
                    raise EngineError(f"could not close worker {wid}'s window: {(err or out).strip()}")
                window_closed = True
            elif world.pane_exists(pane) is not False:
                raise EngineError(f"cannot prove pane {pane} still belongs to worker {wid}; "
                                  "close it manually before retiring.")
    if tree and Path(tree).exists() and window_closed and not keep_worktree:
        # A child that ignores hangup may outlive its window. Release the plan lock while
        # waiting, then recheck both plan state and the tree before removing anything.
        deadline = world.monotonic() + 3
        while True:
            table = world.scan()
            left = [p for p in (table or []) if not procs_mod.is_ssh_controlmaster_mux(p)
                    and procs_mod.under(p.path, str(Path(tree).resolve()))]
            if table is None or not left or world.monotonic() >= deadline:
                break
            remaining = deadline - world.monotonic()
            if remaining <= 0:
                break
            world.sleep(min(0.1, remaining))
        if table is None or left:
            who = ", ".join(f"{p.pid} ({p.cmd.split()[0] if p.cmd else '?'})" for p in left[:5])
            raise EngineError(f"closed worker {wid}'s window, but "
                              + (f"{who} still works inside its worktree" if left else
                                 "the process table could not be read afterwards")
                              + "; kept the tree. Retire again once that has ended.")

    with store.transaction(plan_dir) as doc:
        w = checked_worker(doc)
        if any(w.get(key) != value for key, value in identity_record.items()):
            raise EngineError(f"worker {wid}'s identity or worktree changed while retiring; "
                              "kept the tree. Retire again with the current record.")
        if tree and Path(tree).exists() and not keep_worktree:
            main = checked_tree(doc, tree, repo)
            table = world.scan()
            if table is None:
                raise EngineError(f"cannot read the process table to check that nothing works "
                                  f"inside worker {wid}'s worktree; not removing it.")
            left = [p for p in table if not procs_mod.is_ssh_controlmaster_mux(p)
                    and procs_mod.under(p.path, str(Path(tree).resolve()))]
            if left:
                pids = ", ".join(f"{p.pid} ({p.cmd.split()[0] if p.cmd else '?'})" for p in left[:5])
                raise EngineError(f"processes are working inside worker {wid}'s worktree: {pids}; "
                                  "end them or move them out before retiring.")
            rc, out, err = run(["git", "-C", main, "worktree", "remove", tree])
            if rc != 0:
                raise EngineError(f"could not remove worker {wid}'s worktree: {(err or out).strip()}")
            tree_removed = True
        w["worker"] = "retired"
        w.pop("registry_loss", None)
        w["retired_at"] = _iso(world.now())
        for iid in w.get("items", []):
            rec = doc.get("items", {}).get(iid, {})
            if graph.states(plan, doc).get(iid) in graph.ACTIVE and rec.get("waiting") and \
                    _ask_target_ids(rec.get("wait_target", {})):
                rec["retired_wait"] = {"line": rec["waiting"],
                                       "asks": _ask_target_ids(rec["wait_target"])}
                rec["worker"] = "dead"  # release its slot; retain conversation evidence if any
        _event(plan_dir, world.now(), "", "worker-retire", wid=wid, pane=pane, worktree=tree,
               keep_worktree=keep_worktree)
    actions = (["window closed"] if window_closed else [])
    actions += (["clean worktree removed"] if tree_removed else [])
    actions += (["worktree kept"] if keep_worktree and tree else [])
    return f"worker {wid} retired; {', '.join(actions) if actions else 'registry closed'}; branch kept"


def _linked_worktree_branch(repo: str, tree: str, world: World) -> str | None:
    """Branch at a linked tree of repo, or None if absent or the listing could not be read."""
    try:
        rc, out, _ = world.run(["git", "-C", repo, "worktree", "list", "--porcelain"])
    except (OSError, subprocess.SubprocessError, ValueError):
        return None
    if rc != 0:
        return None
    target = Path(tree).resolve()
    for block in out.split("\n\n"):
        lines = block.splitlines()
        if lines and lines[0].startswith("worktree ") and Path(lines[0][9:]).resolve() == target:
            return next((line[7:] for line in lines[1:] if line.startswith("branch ")), "detached")
    return None


def _local_branch_exists(repo: str, topic: str, world: World) -> bool | None:
    try:
        rc, _, _ = world.run(["git", "-C", repo, "rev-parse", "--verify", "--quiet",
                              f"refs/heads/{topic}"])
        return rc == 0
    except (OSError, subprocess.SubprocessError, ValueError):
        return None


def assign(plan: Plan, plan_dir: Path, world: World, iid: str, wid: str, note: str = "",
           *, adopted: bool = False) -> str:
    """Give an item to a registered worker. zamu records it; the PM delivers the brief,
    because how to reach a worker depends on what it is."""
    it = plan.items.get(iid)
    if it is None:
        raise EngineError(f"no item {iid!r} in plan {plan.name!r}.")
    if it.kind != "build":
        raise EngineError(f"{iid} is a {it.kind} item; only build items have workers.")
    now = world.now()
    bases = _base_commits(it, world)
    with store.transaction(plan_dir) as doc:
        w = doc.get("workers", {}).get(wid)
        if w is None:
            raise EngineError(f"no worker {wid!r}; register it with `zamu worker add`.")
        if w.get("worker") == "parked":
            raise EngineError(f"worker {wid} is parked; resume its item before assigning work.")
        status = _idle_worker_status(plan, w, world, now)
        if w.get("registry_loss"):
            raise EngineError(f"worker {wid} is missing from session-coord; "
                              f"{_repair_action(w['registry_loss'])}, then pulse before assigning.")
        if status in ("dead", "retired") or (status == "unknown" and
                                             (w.get("worker") == "dead" or
                                              (w.get("items") and (w.get("pane") or w.get("session"))))):
            raise EngineError(f"worker {wid} is {status}; register or launch a live worker instead.")
        sts = graph.states(plan, doc)
        rec = _rec(doc, iid)
        if sts[iid] in graph.FINAL:
            raise EngineError(f"{iid} is already {sts[iid]}.")
        if rec.get("wid") and rec["wid"] != wid and rec.get("worker") != "dead":
            raise EngineError(f"{iid} already has a worker ({rec['wid']}, "
                              f"{rec.get('worker', 'unchecked')}); `zamu mark {iid} reset` "
                              "first if that one is gone.")
        if (rec.get("session") and not rec.get("wid") and rec["session"] != w.get("session")
                and rec.get("worker") != "dead"):
            raise EngineError(f"{iid} already has a worker ({rec['session']}); "
                              f"`zamu mark {iid} reset` first if that one is gone.")
        worktree = w.get("worktree") or f"{it.repo.rstrip('/')}/.worktrees/{it.topic}"
        setup = ""
        previous = [old for old in w.get("items", []) if old != iid]
        if previous:
            try:
                base = it.base or launch_mod.default_branch(it.repo, world.run)
            except (launch_mod.LaunchError, OSError, subprocess.SubprocessError, ValueError):
                # A subagent can be registered before the repo exists on this box. Keep the
                # assignment, but do not turn an unreadable origin into a guessed branch.
                base = None
            last = previous[-1]
            same_repo = (plan.items.get(last) is not None and plan.items[last].repo == it.repo
                         and doc.get("items", {}).get(last, {}).get("worktree") == worktree)
            managed = False
            try:
                root = Path(it.repo).resolve() / ".worktrees"
                managed = Path(worktree).resolve().is_relative_to(root) and \
                    _linked_worktree_branch(it.repo, worktree, world) is not None
            except (OSError, ValueError):
                pass
            shared = any(other != wid and other_rec.get("worker") not in ("dead", "retired") and
                         other_rec.get("worktree") == worktree
                         for other, other_rec in doc.get("workers", {}).items()) or \
                any(other != iid and sts.get(other) in graph.ACTIVE + graph.PARKED and
                    other_rec.get("worktree") == worktree
                    for other, other_rec in doc.get("items", {}).items())
            clean = False
            if (same_repo and managed and not shared and
                    all(sts.get(old) == "done" for old in previous) and Path(worktree).is_dir()):
                try:
                    rc, out, _ = world.run(["git", "-C", worktree, "status", "--porcelain",
                                            "--untracked-files=all"])
                    clean = rc == 0 and not out.strip()
                except (OSError, subprocess.SubprocessError, ValueError):
                    clean = False
            fetch = (f"run `{shlex.join(['git', '-C', it.repo, 'fetch', 'origin', base])}`"
                     if base else
                     f"determine and fetch origin's default branch in {it.repo}, then replace "
                     "`origin/DEFAULT_BRANCH` with the fetched origin branch in the next command")
            origin_ref = f"origin/{base or 'DEFAULT_BRANCH'}"
            if clean:
                existing = _local_branch_exists(it.repo, it.topic, world)
                switch = shlex.join(["git", "-C", worktree, "switch", it.topic] if existing else
                                    ["git", "-C", worktree, "switch", "--no-track", "-c",
                                     it.topic, origin_ref])
                setup = f"After reading the briefs, {fetch} and then run `{switch}`."
            else:
                worktree = f"{it.repo.rstrip('/')}/.worktrees/{it.topic}"
                if Path(worktree).exists():
                    branch = _linked_worktree_branch(it.repo, worktree, world)
                    if branch != f"refs/heads/{it.topic}":
                        raise EngineError(f"{worktree} already exists but is not the linked "
                                          f"worktree for branch {it.topic}; inspect it before assigning.")
                    setup = (f"After reading the briefs, use the existing linked worktree "
                             f"{worktree} on branch {it.topic}. Move this session into it before editing.")
                else:
                    existing = _local_branch_exists(it.repo, it.topic, world)
                    add = shlex.join(["git", "-C", it.repo, "worktree", "add", worktree, it.topic]
                                       if existing else
                                       ["git", "-C", it.repo, "worktree", "add", "--no-track",
                                        "-b", it.topic, worktree, origin_ref])
                    setup = (f"After reading the briefs, {fetch} and then run `{add}`. "
                             f"Move this session into {worktree} before editing the new item.")
        rec.update({"state": rec.get("state") if sts[iid] in graph.ACTIVE else "running",
                    "wid": wid, "engine": w.get("engine", "claude"),
                    "session": w.get("session", ""), "pane": w.get("pane", ""),
                    "worktree": worktree, "assignment_setup": setup,
                    "launched": _iso(now), "last_report": _iso(now), "worker": "starting",
                    "last_line": note or f"assigned to {wid}"})
        if worktree != w.get("worktree", ""):
            w["pending_worktree"] = worktree
        else:
            w.pop("pending_worktree", None)
        recorded_bases = rec.setdefault("bases", {})
        recorded_bases.update(bases)
        if actual := _worktree_base_commit(it, worktree, world):
            recorded_bases[it.repo] = actual
        if w.get("ours"):
            rec["ours"] = True
        rec.pop("reopened", None)
        if iid not in w["items"]:
            w["items"].append(iid)
        _event(plan_dir, now, iid, "assign", wid=wid, note=note)
        if adopted:
            _event(plan_dir, now, iid, "adopt", wid=wid, session=w.get("session", ""),
                   pane=w.get("pane", ""))
    msg = f"{iid} assigned to {wid} ({w.get('engine', '?')})"
    if setup:
        msg += "\nworktree setup is in the brief below."
    elif not Path(rec["worktree"]).is_dir():
        msg += (f"\nwarning: {rec['worktree']} does not exist yet. A relaunch would create it "
                "from origin; register the worker again with --worktree once it has moved.")
    return msg


def adopt(plan: Plan, plan_dir: Path, world: World, iid: str, session: str, pane: str,
          worktree: str, note: str, engine: str = "claude", wid: str = "") -> str:
    """Register a worker someone started by hand and assign it this item, in one step.

    Nothing is launched. The cap is not enforced, because the worker already exists; refusing
    would only make the record disagree with the world.
    """
    it = plan.items.get(iid)
    if it is None:
        raise EngineError(f"no item {iid!r} in plan {plan.name!r}.")
    if it.kind != "build":
        raise EngineError(f"{iid} is a {it.kind} item; only build items have workers.")
    wid = wid or iid
    wt = worktree or f"{it.repo.rstrip('/')}/.worktrees/{it.topic}"
    doc = store.read(plan_dir)
    rec = doc["items"].get(iid, {})
    cur = rec.get("wid") or (iid if rec.get("session") else "")
    if cur and rec.get("session") != session and rec.get("worker") != "dead" \
            and graph.states(plan, doc)[iid] in graph.ACTIVE:
        raise EngineError(f"{iid} already has a worker ({rec.get('session') or cur}, "
                          f"{rec.get('worker', 'unchecked')}); `zamu mark {iid} reset` first "
                          "if that one is gone.")
    worker_add(plan_dir, world, wid, engine, session, pane, wt, note)
    out = assign(plan, plan_dir, world, iid, wid, note or "adopted", adopted=True)
    return out.replace(f"{iid} assigned to", f"{iid} adopted: worker", 1) + \
        (f", session {session}" if session else "") + (f", pane {pane}" if pane else "")


# --- report, mark, attach -----------------------------------------------------------------

def doorbell_pass(plan: Plan, plan_dir: Path, world: World) -> None:
    """Ring filed worker mail when its composer is idle, then verify Codex sends.

    A reservation is durable before any keystroke. An uncertain send is never typed again;
    only the exact constant already in Codex's composer can receive one more Enter.
    A ten-per-hour safety ceiling in this plan's worker ledger raises attention.
    """
    unread = getattr(world.coord, "unread_ids", None)
    if unread is None:
        return
    now = world.now()
    snap = store.read(plan_dir)
    workers = {wid: {**w, "items": list(w.get("items", []))}
               for wid, w in snap.get("workers", {}).items()}
    # Older plans can record a worker only on an item. It still has a pane and inbox, and a
    # review item there still needs wait rounds even before anyone sends it a zamu tell.
    for iid, rec in snap.get("items", {}).items():
        if iid not in plan.items or rec.get("state") not in ("running", "review") or not rec.get("pane"):
            continue
        wid = rec.get("wid") or iid
        owner = workers.setdefault(wid, {"items": [], "engine": rec.get("engine"),
                                         "session": rec.get("session"), "pane": rec.get("pane")})
        if iid not in owner["items"]:
            owner["items"].append(iid)
    for wid, worker in workers.items():
        items = [i for i in worker.get("items", []) if i in plan.items]
        active = [i for i in items if snap["items"].get(i, {}).get("state") in ("running", "review")]
        bell = worker.get("doorbell", {})
        if not active or (not bell.get("state") and not any(
                snap["items"].get(i, {}).get("state") == "review" for i in active)):
            continue
        iid = active[-1]
        rec = snap["items"].get(iid, {})
        repo = plan.items[iid].repo
        engine_name = rec.get("engine") or worker.get("engine")
        session = bell.get("session") or rec.get("codex_session") or rec.get("session") or worker.get("session")
        pane = bell.get("pane") or rec.get("pane") or worker.get("pane")
        if repo and pane and not session:
            board = world.coord.board(repo)
            matches = ([row for row in board if row.get("pane") == pane and
                        (not row.get("engine") or row["engine"] == engine_name)]
                       if board is not None else [])
            if len(matches) == 1:
                session = matches[0]["session_id"]
        if not repo or not session or not pane:
            continue
        ids = unread(repo, session)
        if ids is None:
            with store.transaction(plan_dir) as doc:
                for item in active:
                    doc["items"].get(item, {}).pop("review_unread_since", None)
                live = doc.get("workers", {}).get(wid, {}).get("doorbell", {})
                if live.get("state"):
                    live["attention"] = f"doorbell for {wid}: could not check unread mail for pane {pane}"
            continue
        capture = world.pane_capture(pane)
        state = (doorbell.composer(capture) if engine_name == "codex" else
                 doorbell.claude_composer(capture))
        with store.transaction(plan_dir) as doc:
            for item in active:
                r = doc["items"].get(item, {})
                if r.get("state") != "review":
                    continue
                if ids and state in ("empty", "exact"):
                    r.setdefault("review_unread_since", _iso(now))
                else:
                    r.pop("review_unread_since", None)
            live = doc.get("workers", {}).get(wid, {}).setdefault("doorbell", {})
            if not ids:
                live.pop("state", None)
                live.pop("attention", None)
                live.pop("ceiling_attention", None)
                live.pop("working_since", None)
                live.pop("rung_ids", None)
                live.pop("batch_ids", None)
                live.pop("submit_retried", None)
                live.pop("external_rung", None)
                live.pop("send_failed", None)
                live.pop("enter_sent", None)
                continue
            if live.get("external_rung") and not live.get("rung_ids"):
                live["rung_ids"] = sorted(ids)
            if not live.get("state"):
                continue
        rows = world.coord.board(repo)
        matches = ([r for r in rows if r.get("session_id") == session and r.get("pane") == pane]
                   if rows is not None else [])
        identity_ok = (len(matches) == 1 and
                       (not matches[0].get("engine") or matches[0]["engine"] == engine_name) and
                       _registered_worktree_matches(rec, worker,
                                                    matches[0].get("workdir", "")))
        if not identity_ok or world.pane_exists(pane) is not True:
            with store.transaction(plan_dir) as doc:
                doc["workers"][wid]["doorbell"]["attention"] = f"doorbell for {wid}: pane {pane} ownership could not be confirmed"
            continue
        if bell.get("state") == "unconfirmed":
            if state == "exact" and not bell.get("submit_retried"):
                with store.transaction(plan_dir) as doc:
                    live = doc["workers"][wid]["doorbell"]
                    live["submit_retried"] = _iso(now)
                    live["state"] = "submitted"
                    live["batch_ids"] = sorted(ids)
                ok = world.pane_send(pane, None)
                with store.transaction(plan_dir) as doc:
                    live = doc["workers"][wid]["doorbell"]
                    if ok:
                        live["rung_ids"] = live.get("batch_ids") or sorted(ids)
                        live.pop("send_failed", None)
                        live["enter_sent"] = True
                        _event(plan_dir, now, iid, "doorbell_submit", pane=pane, wid=wid)
                    else:
                        live["attention"] = "; ".join(filter(None, (
                            live.get("ceiling_attention"),
                            f"doorbell for {wid}: Enter failed in pane {pane}")))
            elif state == "empty" and bell.get("enter_sent") is True and not bell.get("send_failed"):
                with store.transaction(plan_dir) as doc:
                    live = doc["workers"][wid]["doorbell"]
                    live["state"] = "submitted"
                    live["rung_ids"] = live.get("batch_ids") or sorted(ids)
                    live.pop("attention", None)
            elif state == "other":
                with store.transaction(plan_dir) as doc:
                    live = doc["workers"][wid]["doorbell"]
                    live["attention"] = "; ".join(filter(None, (
                        live.get("ceiling_attention"),
                        f"doorbell for {wid}: pane {pane} composer changed")))
            elif state == "empty":
                with store.transaction(plan_dir) as doc:
                    doc["workers"][wid]["doorbell"].setdefault(
                        "attention", f"doorbell for {wid}: pane {pane} send outcome could not be confirmed")
            continue
        if bell.get("state") != "queued":
            if bell.get("state") == "submitted" and bell.get("submit_retried") and state == "exact":
                with store.transaction(plan_dir) as doc:
                    doc["workers"][wid]["doorbell"]["attention"] = (
                        f"doorbell for {wid}: exact text still unsubmitted in pane {pane} after one retry")
            continue
        if ids.intersection(bell.get("rung_ids", [])):
            with store.transaction(plan_dir) as doc:
                doc["workers"][wid]["doorbell"]["state"] = "submitted"
            continue
        if state not in ("empty", "exact"):
            with store.transaction(plan_dir) as doc:
                live = doc["workers"][wid]["doorbell"]
                if state == "working":
                    since = _parse(live.get("working_since", ""))
                    if since is None:
                        since = now
                        live["working_since"] = _iso(now)
                    live.setdefault("batch_ids", sorted(ids))
                    if now - since >= dt.timedelta(minutes=10):
                        line = doorbell.working_line(capture) or "unknown status"
                        working_attention = (f"doorbell for {wid}: pane {pane} deferred as working "
                                             f"for 10m; last pane line {line!r}")
                        live["attention"] = "; ".join(filter(None, (
                            live.get("ceiling_attention"), working_attention)))
                    else:
                        if live.get("ceiling_attention"):
                            live["attention"] = live["ceiling_attention"]
                        else:
                            live.pop("attention", None)
                else:
                    live.pop("working_since", None)
                    if state is None:
                        live["attention"] = f"doorbell for {wid}: pane {pane} composer is unreadable"
                    elif live.get("ceiling_attention"):
                        live["attention"] = live["ceiling_attention"]
                    else:
                        live.pop("attention", None)
            continue
        with store.transaction(plan_dir) as doc:
            live = doc["workers"][wid]["doorbell"]
            if live.get("state") != "queued":
                continue
            if state == "exact":
                live["state"] = "submitted"
                live["submit_retried"] = _iso(now)
                live["batch_ids"] = sorted(ids)
            else:
                attempts = [_parse(t) for t in live.get("attempts", [])]
                attempts = [t for t in attempts if t and now - t < dt.timedelta(hours=1)]
                live["attempts"] = [_iso(t) for t in attempts]
                if len(attempts) >= 10:
                    live["ceiling_attention"] = (f"doorbell for {wid}: safety ceiling of 10 rings "
                                                 f"in one hour reached for pane {pane}; unread mail remains queued")
                    live["attention"] = live["ceiling_attention"]
                    continue
                live["attempts"].append(_iso(now))
                live["state"] = "unconfirmed"
                live["batch_ids"] = sorted(ids)
            live["enter_sent"] = False
            live.pop("working_since", None)
        ok = True
        if state == "empty":
            ok = world.pane_send(pane, doorbell.DOORBELL)
        if ok:
            ok = world.pane_send(pane, None)
        with store.transaction(plan_dir) as doc:
            live = doc["workers"][wid]["doorbell"]
            if ok:
                live.pop("send_failed", None)
                live.pop("ceiling_attention", None)
                live.pop("attention", None)
                live["enter_sent"] = True
                if engine_name != "codex":
                    live["state"] = "submitted"
                if engine_name != "codex" or state == "exact":
                    live["rung_ids"] = live.get("batch_ids") or sorted(ids)
                _event(plan_dir, now, iid, "doorbell_ring", pane=pane, wid=wid,
                       reused=(state == "exact"))
            else:
                live["send_failed"] = True
                live["attention"] = "; ".join(filter(None, (
                    live.get("ceiling_attention"),
                    f"doorbell for {wid}: send failed in pane {pane}")))


def deliver_resume_messages(plan: Plan, plan_dir: Path, world: World) -> list[str]:
    """Retry a resume message until the relaunched pane is registered and mail is filed."""
    snap = store.read(plan_dir)
    pending = [(iid, rec["resume_message"]) for iid, rec in snap.get("items", {}).items()
               if iid in plan.items and rec.get("resume_message") and
               rec.get("state") in graph.ACTIVE and rec.get("worker") not in ("dead", "parked")]
    delivered = []
    for iid, message in pending:
        try:
            tell(plan, plan_dir, world, iid, message)
        except EngineError:
            continue  # registration can lag the new pane; the next pulse retries
        with store.transaction(plan_dir) as doc:
            rec = doc.get("items", {}).get(iid, {})
            if rec.get("resume_message") == message:
                rec.pop("resume_message", None)
                delivered.append(iid)
    return delivered


def tell(plan: Plan, plan_dir: Path, world: World, item_or_wid: str, text: str) -> str:
    """File to a recorded worker, then ring through zamu's durable doorbell path."""
    if not text.strip():
        raise EngineError("tell needs message text.")
    doc = store.read(plan_dir)
    if item_or_wid in plan.items:
        iid = item_or_wid
        it = plan.items[iid]
        if it.kind != "build":
            raise EngineError(f"{iid} is a {it.kind} item; it has no worker to tell.")
        rec = doc.get("items", {}).get(iid, {})
        wid = rec.get("wid") or iid
        worker = doc.get("workers", {}).get(wid, {})
        repo = it.repo
        items = [iid]
    else:
        wid = item_or_wid
        worker = doc.get("workers", {}).get(wid)
        if worker is None:
            raise EngineError(f"no item or worker {item_or_wid!r} in plan {plan.name!r}.")
        items = [i for i in worker.get("items", []) if i in plan.items]
        repos = {plan.items[i].repo for i in items}
        if len(repos) != 1:
            raise EngineError(f"worker {wid} has no single item repo on record; tell by item id.")
        repo = repos.pop()
        rec = doc.get("items", {}).get(items[-1], {})
    if worker.get("worker") in ("dead", "retired", "parked") or rec.get("worker") in ("dead", "parked"):
        raise EngineError(f"worker {wid} is {worker.get('worker') or rec.get('worker')}; it cannot receive a tell now.")
    engine_name = rec.get("engine") or worker.get("engine", "")
    session = rec.get("codex_session") or rec.get("session") or worker.get("session", "")
    pane = rec.get("pane") or worker.get("pane", "")
    if not repo or (not session and not pane):
        raise EngineError(f"worker {wid} has no repo or session/pane identity on record.")

    rows = world.coord.board(repo)
    if rows is None:
        raise EngineError(f"could not check session-coord registration for worker {wid}; nothing sent.")
    # A session id survives window changes. Codex workers launched by zamu have a
    # recorded pane but no session id until their rollout can be inspected.
    if session:
        matches = [row for row in rows if row.get("session_id") == session]
        address = session
    else:
        matches = [row for row in rows if pane and row.get("pane") == pane]
        address = pane
    if len(matches) != 1 or (matches[0].get("engine") and matches[0]["engine"] != engine_name):
        raise EngineError(f"worker {wid} is not registered with session-coord at its recorded identity; nothing sent.")
    registered_pane = matches[0].get("pane", "")
    if not _registered_worktree_matches(rec, worker, matches[0].get("workdir", "")):
        raise EngineError(f"worker {wid}'s registered worktree changed; nothing sent.")
    if pane and registered_pane and registered_pane != pane:
        raise EngineError(f"worker {wid}'s registered pane changed from {pane} to {registered_pane}; nothing sent.")
    if pane:
        exists = world.pane_exists(pane)
        if exists is False:
            raise EngineError(f"worker {wid}'s pane {pane} is gone; nothing sent.")
        if exists is None:
            raise EngineError(f"could not check pane {pane} for worker {wid}; nothing sent.")

    ok, note = world.coord.msg(repo, address, text, worker=True, no_ring=True)
    # A race after the board read can make session-coord's unregistered path return success
    # for a direct send or held mail. Only its registered-inbox confirmation counts here.
    if not ok or not note.startswith("filed for "):
        raise EngineError(f"session-coord could not deliver to worker {wid}: {note or 'no inbox confirmation'}")
    unread = getattr(world.coord, "unread_ids", None)
    current_ids = unread(repo, matches[0]["session_id"]) if unread else None
    external_rung = " and rang (" in note
    external_unknown = "doorbell outcome unknown" in note
    with store.locked(plan_dir):
        for iid in items:
            _event(plan_dir, world.now(), iid, "tell", wid=wid, text=text[:80])
    with store.transaction(plan_dir) as doc:
        owner = doc.setdefault("workers", {}).setdefault(wid, {
            "items": items, "engine": engine_name, "session": session, "pane": pane})
        live = owner.setdefault("doorbell", {})
        if live.get("pane") and live["pane"] != (registered_pane or pane):
            live.pop("ceiling_attention", None)
        live.update({"repo": repo, "session": matches[0]["session_id"],
                     "pane": registered_pane or pane})
        old_batch = set(live.get("batch_ids", []))
        # A failed inbox peek cannot prove that a previous ring still covers this mail.
        # Queueing may cost one extra budgeted ring, but retaining a submitted retry state
        # can strand a wholly new unread batch without any attention.
        if ((current_ids is None and not (external_rung or external_unknown)) or
                (old_batch and current_ids is not None and old_batch.isdisjoint(current_ids))):
            for key in ("state", "submit_retried", "rung_ids", "batch_ids", "external_rung", "send_failed", "enter_sent", "working_since"):
                live.pop(key, None)
        if external_rung:
            live["state"] = "submitted"
            live.pop("working_since", None)
            live["external_rung"] = True
            live["enter_sent"] = True
            live.pop("submit_retried", None)
            if current_ids is not None:
                live["batch_ids"] = sorted(current_ids)
                live["rung_ids"] = sorted(current_ids)
        elif external_unknown:
            live["state"] = "unconfirmed"
            live.pop("working_since", None)
            live["enter_sent"] = True
            if current_ids is not None:
                live["batch_ids"] = sorted(current_ids)
        elif live.get("state") not in ("unconfirmed",) and not (
                live.get("state") == "submitted" and live.get("submit_retried")):
            if live.get("state") != "queued":
                live.pop("working_since", None)
            live["state"] = "queued"
            live.pop("submit_retried", None)
            live.pop("external_rung", None)
        if not live.get("ceiling_attention"):
            live.pop("attention", None)
    if not external_unknown:
        doorbell_pass(plan, plan_dir, world)
    bell = store.read(plan_dir).get("workers", {}).get(wid, {}).get("doorbell", {})
    status = ("needs attention" if bell.get("attention") else
              "pending" if bell.get("state") == "queued" else
              "sent, verifying" if bell.get("state") == "unconfirmed" else "sent")
    return f"told {wid}: mail filed; doorbell {status}"


def _apply_report(plan: Plan, plan_dir: Path, doc: dict[str, Any], iid: str, state: str,
                  line: str, now: dt.datetime, verdict: oracles.Verdict | None,
                  evidence: str = "", pane: str = "", target: dict[str, Any] | None = None,
                  world: World | None = None) -> str:
    """Apply a command or file report while the plan transaction is held."""
    it = plan.items[iid]
    rec = _rec(doc, iid)
    if (state == "running" and rec.get("parked") and
            (rec.get("state") == "parked" or rec.get("worker") == "parked")):
        raise ParkedReportError(f"{iid}'s worker is parked; resume its conversation before reporting.")
    closed = False
    if rec.get("state") in graph.FINAL or it.pinned:
        outcome = f"{iid} is already {it.pinned or rec['state']}; report recorded only"
    elif state in FLAGS:
        _clear_flags(rec)
        rec[state] = line
        if state == "waiting":
            if target is not None:
                _initial_ask_change(iid, target)
                rec["wait_target"] = target
        outcome = f"{iid} flagged {state}"
    elif state == "done":
        _clear_flags(rec)
        if verdict is not None and verdict.ok is True:
            rec["state"] = "done"
            closed = True
            rec.pop("reopened", None)
            rec.pop("stale", None)
            outcome = f"{iid} done; oracle agrees ({verdict.detail})" + (
                _ripple(plan, doc, iid, world) if world else "")
        else:
            rec["state"] = "review"
            rec["claimed_done"] = True
            why = verdict.detail if verdict else "its oracle is manual"
            outcome = f"{iid} claimed done, held in review: {why}"
        if verdict is not None:
            rec["oracle"] = {"ok": verdict.ok, "detail": verdict.detail, "checked": _iso(now)}
    else:
        rec["state"] = state
        _clear_flags(rec)
        outcome = f"{iid} {state}"
    rec["last_report"] = _iso(now)
    rec["last_line"] = line
    for r in prwatch.refs_in(line) + prwatch.refs_in(evidence):
        if r not in rec.setdefault("prs", []):
            rec["prs"].append(r)
    if evidence:
        _add_evidence(doc, rec, evidence, "worker report", now)
    _event(plan_dir, now, iid, "report", state=state, line=line, outcome=outcome,
           pane=pane, from_pm=bool(pane and doc.get("pm", {}).get("pane") == pane),
           **({"oracle": list(it.oracle)} if closed else {}),
           **({"evidence": evidence} if evidence else {}))
    return outcome


def _message_pm(pm: dict[str, Any], world: World, plan_name: str,
                outcome: str, line: str) -> None:
    from_pm = bool(pm.get("pane")) and pm.get("pane") == world.pane()
    if pm.get("repo") and pm.get("target") and not from_pm:
        world.coord.msg(pm["repo"], pm["target"],
                        f"zamu: {outcome}. Worker says: {line}. Run `zamu pulse --plan "
                        f"{plan_name}`.")


def report(plan: Plan, plan_dir: Path, world: World, iid: str, state: str, line: str,
           evidence: str = "", on: str = "", claim_pids: list[int] | None = None) -> str:
    """A worker's word. `done` is checked against the oracle and is not believed alone."""
    if iid not in plan.items:
        raise EngineError(f"no item {iid!r} in plan {plan.name!r}.")
    if state not in REPORT_STATES:
        raise EngineError(f"report state must be one of {list(REPORT_STATES)}.")
    if on and state != "waiting":
        raise EngineError("--on is only valid for a waiting report")
    claim_pids = claim_pids or []
    if any(pid <= 0 for pid in claim_pids):
        raise EngineError("--claim-pid needs a positive process id")
    claim_keys = []
    if claim_pids:
        ps = world.scan()
        if ps is None:
            raise EngineError("could not read the process table; no pid claimed")
        by_pid = {p.pid: p for p in ps}
        for pid in claim_pids:
            if pid not in by_pid:
                raise EngineError(f"pid {pid} is not in the process table; no pid claimed")
            claim_keys.append(by_pid[pid].key)
        claim_keys = list(procs_mod.claim_roots(ps, {key: True for key in claim_keys}))
    it = plan.items[iid]
    now = world.now()
    worktree_proofs = _pending_worktree_proofs(plan, store.read(plan_dir), world,
                                               reported_iid=iid)
    target = _wait_target(on, world.cwd(), it.repo, world) if on else None
    if state == "waiting" and not on:
        target = _inferred_ask_target(line, it.repo, world)
    verdict = None
    if state == "done" and it.oracle and not oracles.is_manual(it.oracle):
        cwd = it.repo if it.repo and Path(it.repo).is_dir() else str(plan_dir)
        verdict = oracles.check(it.oracle, cwd, world.oracle_run)
    with store.transaction(plan_dir) as doc:
        if claim_keys:
            rec = _rec(doc, iid)
            wid = rec.get("wid") or iid
            worker = doc.get("workers", {}).get(wid)
            if not worker or iid not in worker.get("items", []) or worker.get("worker") in ("dead", "retired"):
                raise EngineError(f"{iid} has no active registered worker to claim a pid")
            owned = worker.setdefault("claimed_pids", [])
            for key in claim_keys:
                if key not in owned:
                    owned.append(key)
            _sync_claimed_pids(doc, ps)
        _promote_pending_worktrees(doc, worktree_proofs)
        rec = _rec(doc, iid)
        try:
            discoveries.copy(plan_dir, iid, rec.get("worktree", ""), rec)
        except discoveries.DiscoveryError as e:
            raise EngineError(str(e)) from None
        rec.pop("discovery_read_error", None)
        outcome = _apply_report(plan, plan_dir, doc, iid, state, line, now, verdict, evidence,
                                world.pane(), target, world)
        pm = dict(doc.get("pm", {}))
    if state in ("review", "done") + FLAGS:
        _message_pm(pm, world, plan.name, outcome, line)
    if state == "review" and it.merged_by == "external":
        park_due(plan, plan_dir, Config(), world, only={iid}, reporter_pid=os.getpid())
    return outcome


def mark(plan: Plan, plan_dir: Path, world: World, iid: str, state: str, note: str,
         evidence: str = "") -> str:
    """A human or the PM overriding the record: close a manual item, abandon, or reset."""
    if iid not in plan.items:
        raise EngineError(f"no item {iid!r} in plan {plan.name!r}.")
    if state not in MARK_STATES:
        raise EngineError(f"mark state must be one of {list(MARK_STATES)}.")
    now = world.now()
    with store.transaction(plan_dir) as doc:
        rec = _rec(doc, iid)
        if state == "reset":
            doc["items"][iid] = {k: v for k, v in rec.items() if k in ("ask", "ask_repo")}
        else:
            rec["state"] = state
            _clear_flags(rec)
            rec.pop("reopened", None)
            rec.pop("stale", None)
        rec = doc["items"][iid]
        rec["note"] = note
        if evidence:
            _add_evidence(doc, rec, evidence, "mark", now)
        _event(plan_dir, now, iid, "mark", state=state, note=note,
               **({"oracle": list(plan.items[iid].oracle)} if state == "done" else {}))
        ripple = _ripple(plan, doc, iid, world) if state == "done" else ""
    return f"{iid} marked {state}{ripple}"


def verify(plan: Plan, plan_dir: Path, world: World, iid: str, ok: str = "",
           fail: str = "") -> str:
    """Re-establish a done item's evidence, typically after a pin it rests on moved.

    With neither flag, the oracle runs now. `--ok <evidence>` records a check done elsewhere --
    an expensive falsifier a worker ran -- and `--fail <why>` reopens the item. A reopened item
    is not closed again by its oracle alone, since the oracle may be what failed to notice: it
    needs a worker's `done` or another `verify`.
    """
    it = plan.items.get(iid)
    if it is None:
        raise EngineError(f"no item {iid!r} in plan {plan.name!r}.")
    now = world.now()
    verdict = None
    if not ok and not fail:
        if not it.oracle or oracles.is_manual(it.oracle):
            raise EngineError(f"{iid}'s oracle is manual; run the check and record it with "
                              "--ok <evidence> or --fail <why>.")
        cwd = it.repo if it.repo and Path(it.repo).is_dir() else str(plan_dir)
        verdict = oracles.check(it.oracle, cwd, world.oracle_run)
        if verdict.ok is None:
            return f"{iid}: could not check ({verdict.detail}); nothing changed"
    with store.transaction(plan_dir) as doc:
        rec = _rec(doc, iid)
        good = bool(ok) or (verdict is not None and verdict.ok is True)
        why = fail or (verdict.detail if verdict else "")
        if good:
            rec.pop("stale", None)
            rec.pop("reopened", None)
            rec["state"] = "done"
            _add_evidence(doc, rec, ok or verdict.detail, "verify", now)
            outcome = f"{iid} verified at pins {_pin_snapshot(doc) or '{}'}"
        else:
            for k in ("state", "stale", "claimed_done"):
                rec.pop(k, None)
            rec["reopened"] = f"{now.date()}: {why}"
            outcome = f"{iid} reopened: {why}"
        _event(plan_dir, now, iid, "verify", ok=good, detail=ok or why,
               **({"oracle": list(it.oracle)} if good else {}))
    return outcome


def attach(plan_dir: Path, world: World, repo: str, target: str, pane: str = "",
           tmux_session: str = "") -> str:
    """Record where the PM session is, so worker reports and the watcher can wake it through
    session-coord, and so the watcher opens worker windows in the PM's tmux session."""
    with store.transaction(plan_dir) as doc:
        old = doc.get("pm", {})
        doc["pm"] = {"repo": repo, "target": target, "pane": pane,
                     "tmux_session": tmux_session, "since": _iso(world.now()),
                     "claude_config_dir": str(deps_mod.config_dir()),
                     "status": "attached", "ask_count": old.get("ask_count", 0),
                     "dead_ask": old.get("dead_ask", "")}
    return f"worker reports will message {target} in {repo}"


def _worker_config_dir(plan: Plan, doc: dict[str, Any], it: Item, worktree: str,
                       directory_rule: bool = True) -> str | None:
    """Resolve an item's account, then the directory's marker and direnv conventions."""
    if it.claude_config_dir:
        return it.claude_config_dir
    return _directory_config_dir(plan, doc, worktree, directory_rule)


def _directory_config_dir(plan: Plan, doc: dict[str, Any], worktree: str,
                          directory_rule: bool = True) -> str | None:
    """Resolve a worker or PM directory's Claude account."""
    home = Path.home()
    root = home / "code"
    path = Path(worktree)
    ancestors = []
    while path == root or root in path.parents:
        ancestors.append(path)
        path = path.parent
    for path in ancestors:
        marker = path / ".claude-account"
        try:
            marker.stat()
        except FileNotFoundError:
            continue
        except OSError:
            return None
        if marker.is_file():
            try:
                value = marker.read_text().splitlines()[0].strip()
            except OSError:
                return None
            except IndexError:
                raise EngineError(f"account marker {marker} is empty") from None
            account = Path(value).expanduser()
            if not account.is_absolute():
                raise EngineError(f"account marker {marker} needs an absolute config directory")
            return str(account)
    if not directory_rule:
        return (doc.get("pm", {}).get("claude_config_dir") or plan.claude_config_dir
                or doc.get("deps", {}).get("config_dir") or str(deps_mod.config_dir()))
    for path in ancestors:
        envrc = path / ".envrc"
        try:
            envrc.stat()
        except FileNotFoundError:
            continue
        except OSError:
            return None
        if not envrc.is_file():
            continue
        try:
            lines = envrc.read_text().splitlines()
        except OSError:
            return None
        for line in lines:
            if "CLAUDE_CONFIG_DIR" not in line:
                continue
            try:
                parts = shlex.split(line, comments=True)
            except ValueError:
                return None
            if not parts or parts[0] != "export" or len(parts) < 2 or not parts[1].startswith(
                    "CLAUDE_CONFIG_DIR="):
                continue
            if len(parts) != 2:
                return None
            value = parts[1].partition("=")[2]
            if value.startswith("$HOME/"):
                value = str(home / value[len("$HOME/"):])
            elif value.startswith("~/"):
                value = str(home / value[2:])
            if not Path(value).is_absolute():
                return None
            return value
    personal = home / ".claude-personal"
    return str(personal if personal.is_dir() else home / ".claude")


def prepare_pm(plan: Plan, plan_dir: Path, cfg: Config, world: World, action: str,
               tmux_session: str = "") -> launch_mod.Launch:
    """The command for a fresh PM, after checking the previous target when there is one."""
    brief = plan_dir / "pm.md"
    if not brief.is_file():
        raise EngineError(f"{brief} is missing; write the plan's standing PM brief first.")
    doc = store.read(plan_dir)
    pm = doc.get("pm", {})
    repo = pm.get("repo") or plan.pm_repo or world.cwd()
    session = tmux_session or pm.get("tmux_session", "")
    if not repo:
        raise EngineError("no PM repo is recorded and the current directory is unavailable.")
    if not session:
        raise EngineError("no PM tmux session is recorded; give --tmux-session.")
    if pm.get("status") == "starting":
        raise EngineError("a PM was just started; wait for it to attach before starting another.")
    target = pm.get("target", "")
    if target:
        live = world.coord.live_target(repo, target)
        if live is None:
            raise EngineError(f"could not check whether PM {target} is alive; retry when session-coord answers.")
        if live:
            raise EngineError(f"PM {target} is still alive; close it before starting another.")
        sid = pm.get("session") or (target if _session_uuid(target) else "")
        repair = _registry_loss(repo, sid, pm.get("pane", ""), "claude", live, world,
                                pm.get("coord_pid"), pm.get("coord_start", ""),
                                name=target if target != sid else "", proof_token=target)
        if repair:
            raise EngineError(f"PM {target} is still running in pane {pm['pane']}, but is missing "
                              f"from session-coord; {_repair_action(repair)}.")
    elif action == "restart":
        raise EngineError("no PM has been attached to restart; use `zamu pm start`.")
    launcher = cfg.engines["claude"][0] if cfg.engines["claude"] else ""
    account = (plan.claude_config_dir or pm.get("claude_config_dir") or
               _directory_config_dir(plan, doc, repo, Path(launcher).name == "claude-acct"))
    if account is None:
        raise EngineError(f"could not read {repo}'s Claude account marker")
    ln = replace(launch_mod.plan_pm_launch(plan, repo, session, cfg.engines["claude"],
                                           account),
                 pm_guard=(target, pm.get("status", ""), pm.get("since", "")))
    _require_workspace_trust(ln, world)
    return ln


def commit_pm(plan: Plan, plan_dir: Path, cfg: Config, world: World,
              ln: launch_mod.Launch, action: str) -> dict[str, str]:
    """Start the PM and record the fresh target under the plan lock."""
    # Recheck just before the state transaction, including session-coord's liveness answer.
    current = prepare_pm(plan, plan_dir, cfg, world, action, ln.tmux_session)
    if (current.worktree != ln.worktree or current.pm_guard != ln.pm_guard or
            current.claude_config_dir != ln.claude_config_dir):
        raise EngineError("the PM attachment changed since planning the launch; run the command again.")
    with store.transaction(plan_dir) as doc:
        pm = doc.get("pm", {})
        if (pm.get("target", ""), pm.get("status", ""), pm.get("since", "")) != ln.pm_guard:
            raise EngineError("the PM attachment changed while launching; run the command again.")
        _require_workspace_trust(ln, world)
        got = launch_mod.execute(ln, world.run)
        doc["pm"] = {**pm, "repo": ln.worktree, "target": ln.pm_target, "pane": got.get("pane", ""),
                     "tmux_session": ln.tmux_session,
                     "claude_config_dir": ln.claude_config_dir,
                     "status": "starting", "since": _iso(world.now())}
        for field_name in ("session", "coord_pid", "coord_start", "registry_loss"):
            doc["pm"].pop(field_name, None)
    return got


def check_pm(plan: Plan, plan_dir: Path, cfg: Config, world: World) -> list[str]:
    """Watch the attached PM and file one recovery ask for each confirmed outage."""
    snap = store.read(plan_dir)
    recorded = snap.get("pm", {})
    repo, target = recorded.get("repo", ""), recorded.get("target", "")
    if not repo or not target:
        return []
    alive = world.coord.live_target(repo, target)
    if alive is None:
        return []  # not seeing the board is not proof of death
    now = world.now()
    sid = recorded.get("session") or (target if _session_uuid(target) else "")
    loss = _registry_loss(repo, sid, recorded.get("pane", ""), "claude", alive, world,
                          recorded.get("coord_pid"), recorded.get("coord_start", ""),
                          name=target if target != sid else "", proof_token=target,
                          starting_at=_parse(recorded.get("since", ""))
                          if recorded.get("status") == "starting" else None,
                          now=now, grace=dt.timedelta(minutes=cfg.launch_grace_minutes))
    old_ask = recorded.get("dead_ask", "") if alive or loss else ""
    dissolved, dissolve_note = True, ""
    if old_ask:
        dissolved, dissolve_note = world.coord.ask_dissolve(repo, old_ask)
        if not dissolved:
            open_asks = world.coord.open_asks(repo)
            dissolved = open_asks is not None and old_ask not in open_asks
    changes = []
    with store.transaction(plan_dir) as doc:
        pm = doc.get("pm", {})
        if (pm.get("repo") != repo or pm.get("target") != target or
                pm.get("pane", "") != recorded.get("pane", "") or
                pm.get("dead_ask", "") != recorded.get("dead_ask", "")):
            return []  # an attach or launch changed the PM while we looked
        if alive or loss:
            if pm.get("status") != "live":
                changes.append("PM seen alive")
            pm["status"] = "live"
            pm.pop("ask_error", None)
            if dissolved:
                if old_ask:
                    changes.append(f"PM recovery ask {old_ask} dissolved")
                pm.pop("dead_ask", None)
                pm.pop("ask_dissolve_error", None)
            else:
                pm["ask_dissolve_error"] = dissolve_note or f"could not dissolve {old_ask}"
            row = getattr(world.coord, "last_target_row", None) if alive else None
            if row and row.get("session_id") and row.get("pane") == pm.get("pane"):
                pm["session"] = row["session_id"]
                if isinstance(row.get("claude_pid"), int):
                    pm["coord_pid"] = row["claude_pid"]
                    pm["coord_start"] = str(row.get("pid_started", ""))
            if loss:
                if pm.get("registry_loss") != loss:
                    changes.append(f"PM {target} missing from session-coord; {_repair_action(loss)}")
                pm["registry_loss"] = loss
            else:
                pm.pop("registry_loss", None)
            return changes
        pm.pop("registry_loss", None)
        since = _parse(pm.get("since", ""))
        if (pm.get("status") == "starting" and since and
                now - since < dt.timedelta(minutes=cfg.launch_grace_minutes)):
            return []
        if pm.get("status") != "dead":
            changes.append("PM gone")
        pm["status"] = "dead"
        if pm.get("dead_ask") or cfg.escalate != "session-coord":
            return changes
        from . import render
        sts = graph.states(plan, doc)
        active = any(state in graph.ACTIVE for state in sts.values())
        attention = [line for line in render.summary(plan, doc, cfg, now)["attention"]
                     if not line.startswith(("PM gone", "PM recovery escalation"))]
        if not active and not attention:
            return changes
        count = pm.get("ask_count", 0) + 1
        tag = ask_tag(plan, f"pm-gone-{count}", "A")
        prompt = f"The PM for plan {plan.name} is gone; run `zamu pm restart {plan.name}`."
        ok, note = world.coord.ask_add(repo, tag, "A", prompt)
        if ok:
            pm["ask_count"] = count
            pm["dead_ask"] = tag
            pm.pop("ask_error", None)
            changes.append(f"PM recovery escalated as {tag}")
            _event(plan_dir, now, "pm", "pm_gone", tag=tag, repo=repo, note=note)
        else:
            pm["ask_error"] = note
            changes.append(f"PM recovery escalation failed: {note}")
    return changes


def stalled(plan: Plan, doc: dict[str, Any], cfg: Config, now: dt.datetime) -> list[str]:
    sts = graph.states(plan, doc)
    out = []
    for iid in plan.items:
        rec = doc["items"].get(iid, {})
        last = _parse(rec.get("last_report", ""))
        if (sts[iid] == "running" and not rec.get("waiting") and last and
                now - last > dt.timedelta(hours=cfg.stall_hours)):
            out.append(iid)
    return out


def reap(plan: Plan, plan_dir: Path, cfg: Config, world: World, go: bool,
         kill=procs_mod.kill) -> list[str]:
    """Leftovers no live worker can be waiting on. Lists them; kills them only with `go`."""
    ps = world.scan()
    if ps is None:
        raise EngineError("the process table cannot be read here (no /proc); nothing to reap.")
    with store.transaction(plan_dir) as doc:
        _sync_claimed_pids(doc, ps)
    sts = graph.states(plan, doc)
    now = world.now()
    live_by_repo: dict[str, set[str] | None] = {}
    for wid, w in doc.get("workers", {}).items():
        if w.get("worker") == "retired":
            continue
        repo = next((plan.items[i].repo for i in w.get("items", []) if i in plan.items), "")
        if w.get("session") and repo and repo not in live_by_repo:
            live_by_repo[repo] = world.coord.live_sessions(repo)
        w["worker"] = _liveness(w, live_by_repo.get(repo), world, now, dt.timedelta(0))
        for iid in w.get("items", []):
            rec = doc.get("items", {}).get(iid, {})
            if rec.get("wid") == wid:
                rec["worker"] = w["worker"]
    for iid, it in plan.items.items():
        rec = doc.get("items", {}).get(iid, {})
        if rec.get("wid") in doc.get("workers", {}) or not (rec.get("session") or rec.get("pane")):
            continue
        if rec.get("session") and it.repo not in live_by_repo:
            live_by_repo[it.repo] = world.coord.live_sessions(it.repo)
        rec["worker"] = _liveness(rec, live_by_repo.get(it.repo), world, now, dt.timedelta(0))
    roots = world.pane_pids()
    pane_owners, claims = worker_process_owners(plan, plan_dir, doc, sts, world)
    claims.update({key: claims[root] for key, root in procs_mod.claim_roots(ps, claims).items()})
    found = procs_mod.analyse(ps, trees(plan, doc, sts), doc.get("procs", {}),
                              now.timestamp(), cfg.idle_minutes, own_pids=(os.getpid(),),
                              protected=None if roots is None else procs_mod.protected_pids(ps, roots),
                              identities=worker_identities(plan, plan_dir, doc, sts),
                              plan_name=plan.name, pane_owners=pane_owners, claims=claims)
    out = []
    for f in found:
        line = (f"pid {f.proc.pid} [{f.item or 'no item'}] {', '.join(f.why)}: "
                f"{f.proc.cmd[:80]}  (cwd {f.proc.cwd})")
        if not f.reapable:
            why = ("tmux could not be asked which processes are live sessions" if roots is None
                   else "it is live, in a pane, or not orphaned; tell whoever owns it")
            out.append(f"leave  {line} -- {why}")
        elif go:
            out.append(f"{kill(f.proc)}  {line}")
        else:
            out.append(f"would kill  {line}")
    return out


# --- dependency drift ------------------------------------------------------------------------

def dep_sources(plan: Plan, world: World, config_dir: str = "") -> "list[deps_mod.Source] | None":
    """The tool sources this plan's sessions depend on, or None when they could not be found."""
    try:
        if world.dep_sources is not None:
            return world.dep_sources(plan)
        return deps_mod.discover(Path(config_dir) if config_dir else deps_mod.config_dir(),
                                 deps_mod.cli_names(), world.which,
                                 plan.depends_on_tools)
    except (OSError, ValueError, TypeError, AttributeError):
        # Discovery reads files other programs write; a shape it did not expect is could not look.
        return None


def _dep_snaps(sources: "list[deps_mod.Source]") -> dict[str, dict[str, Any] | None]:
    return {s.key: deps_mod.snapshot(s) for s in sources}


def _snap_id(snap: dict[str, Any]) -> str:
    return deps_mod.notice_id(snap)


def _pm_config_dir(plan: Plan, doc: dict[str, Any]) -> str:
    return (doc.get("pm", {}).get("claude_config_dir") or plan.claude_config_dir
            or doc.get("deps", {}).get("config_dir") or str(deps_mod.config_dir()))


def dep_baseline(plan: Plan, plan_dir: Path, world: World, why: str = "pm") -> str:
    """Record what every tool source is now, as the version the PM session started on.

    Run when a PM starts, restarts or attaches, and by `zamu pm rebaseline` after the PM has
    acted on a change. A source that cannot be read is left out of the baseline, and the next
    check reports it once as unreadable.
    """
    now = world.now()
    for _ in range(2):
        account = _pm_config_dir(plan, store.read(plan_dir))
        sources = dep_sources(plan, world, account)
        if sources is None:
            return "tools baseline: could not find the tool sources; nothing recorded"
        snaps = _dep_snaps(sources)
        good = {k: v for k, v in snaps.items() if v is not None}
        with store.transaction(plan_dir) as doc:
            if _pm_config_dir(plan, doc) != account:
                continue  # an attach changed the account while discovery ran
            doc["deps"] = {"at": _iso(now), "config_dir": account,
                           "base": good, "seen": dict(good), "changes": {},
                           "unreadable": [], "labels": {s.key: s.label for s in sources}}
            _event(plan_dir, now, "", "deps_baseline", why=why, sources=len(good),
                   unreadable=len(snaps) - len(good))
        bad = sorted(s.label for s in sources if snaps[s.key] is None)
        return (f"tools baseline: {len(good)} sources recorded"
                + (f"; unreadable: {', '.join(bad)}" if bad else ""))
    return "tools baseline: PM account changed during discovery; retry rebaseline"


def worker_dep_baseline(plan: Plan, world: World, config_dir: str = "") -> dict[str, Any] | None:
    """The sources' versions at a worker's launch, so it is told only about later changes."""
    sources = dep_sources(plan, world, config_dir)
    if sources is None:
        return None
    return {k: v for k, v in _dep_snaps(sources).items() if v is not None}


def _dep_action(classes: dict[str, list[str]], skill_paths: dict[str, str]) -> str:
    acts = []
    if deps_mod.SESSION in classes:
        acts.append("continue-handoff at the next quiet point")
    for name in deps_mod.skills_in(classes):
        where = skill_paths.get(name, "")
        acts.append(f"read {where or 'the new ' + name + ' SKILL.md'} before next using {name}")
    return "; ".join(acts) or "nothing to do"


def _subjects(subjects: list[str], n: int = 3) -> str:
    if not subjects:
        return ""
    more = f" (+{len(subjects) - n} more)" if len(subjects) > n else ""
    return " — " + "; ".join(subjects[:n]) + more


def dep_pass(plan: Plan, plan_dir: Path, world: World, *,
             pm_notices: list[tuple[str, str, str]] | None = None) -> tuple[list[str], list[str]]:
    """Compare every tool source with the PM's baseline and each worker's; report each change once.

    Returns (lines that need the PM, lines that need nothing). A change only to CLIs needs
    nothing, since a CLI runs fresh on every call, so it is recorded but does not wake the PM.
    Live workers are told, once, about a changed skill their current step uses.
    """
    snap = store.read(plan_dir)
    dd = snap.get("deps")
    account = _pm_config_dir(plan, snap)
    baseline_account = (dd or {}).get("config_dir")
    pm_scan = True
    pm_wake: list[str] = []
    if dd and (not baseline_account or baseline_account != account):
        pm_scan = False
        detail = (f"PM account baseline is unknown; run `zamu pm rebaseline {plan.name}`"
                  if not baseline_account else
                  f"PM account differs from tools baseline ({baseline_account} -> {account}); "
                  f"run `zamu pm rebaseline {plan.name}`")
        with store.transaction(plan_dir) as doc:
            live = doc.get("deps")
            if (live and live.get("at") == dd.get("at") and
                    live.get("config_dir") == baseline_account and
                    _pm_config_dir(plan, doc) == account and
                    live.get("account_notice") != detail):
                live["account_notice"] = detail
                _event(plan_dir, world.now(), "", "deps_account", line=detail)
                pm_wake.append(f"tools: {detail}")
    elif dd and dd.get("account_notice"):
        with store.transaction(plan_dir) as doc:
            live = doc.get("deps")
            if (live and live.get("at") == dd.get("at") and
                    live.get("config_dir") == account and
                    _pm_config_dir(plan, doc) == account):
                live.pop("account_notice", None)
    sources = dep_sources(plan, world, account) if pm_scan else []
    if sources is None:
        pm_scan = False
        sources = []
    snaps = _dep_snaps(sources)
    now = world.now()
    # Lines are kept with the source they are about until the write, so a pass that loses a
    # race drops exactly its own lines, never another source's with the same text.
    wake_k: list[tuple[str, str]] = []
    quiet_k: list[tuple[str, str]] = []
    updates: dict[str, tuple[dict[str, Any] | None, dict[str, Any], dict[str, Any] | None]] = {}
    unread = set((dd or {}).get("unreadable", []))
    readable: set[str] = set()
    if dd and pm_scan:
        base, seen = dd.get("base", {}), dd.get("seen", {})
        for s in sources:
            cur = snaps[s.key]
            if cur is None:
                if s.key not in unread:
                    unread.add(s.key)
                    wake_k.append((s.key, f"tools: {s.label} unreadable ({s.key}); "
                                          "not counted as a change"))
                continue
            unread.discard(s.key)
            readable.add(s.key)
            prev = seen.get(s.key)
            if deps_mod.same(cur, prev):
                continue
            b = base.get(s.key)
            new = deps_mod.diff(s, prev if prev is not None else b, cur)
            cum = deps_mod.diff(s, b, cur) if b is not None else new
            paths = {n: deps_mod.skill_path(s, cur, n) for n in deps_mod.skills_in(cum["classes"])}
            rec = ({"label": s.label, "classes": cum["classes"], "subjects": cum["subjects"],
                    "skills": paths} if cum["classes"] and not deps_mod.same(cur, b) else None)
            updates[s.key] = (prev, cur, rec)
            if not new["classes"]:
                continue
            line = (f"tools: {s.label} changed ({deps_mod.describe(new['classes'], s.label)})"
                    + _subjects(new["subjects"]) + f"; {_dep_action(new['classes'], paths)}")
            (quiet_k if set(new["classes"]) == {deps_mod.CLI} else wake_k).append((s.key, line))
        # A baselined source that discovery no longer finds (a removed settings.json, an
        # uninstalled plugin) could not be looked at: said once, never as a change.
        found = {s.key for s in sources}
        labels = dd.get("labels", {})
        for key in sorted(set(base) - found):
            # A source can still exist but be absent from another account's discovery graph.
            # That is not evidence that the source has disappeared.
            if not key.startswith("plugin:"):
                try:
                    Path(key).stat()
                except FileNotFoundError:
                    pass
                except OSError:
                    if key not in unread:
                        unread.add(key)
                        wake_k.append((key, f"tools: {labels.get(key, key)} unreadable ({key}); "
                                            "not counted as a change"))
                    continue
                else:
                    continue
            if key not in unread:
                unread.add(key)
                wake_k.append((key, f"tools: {labels.get(key, key)} no longer found ({key}); "
                                    "not counted as a change"))

    tells: list[tuple[str, str, str]] = []
    sts = graph.states(plan, snap)
    worker_scans: dict[str, tuple[list[deps_mod.Source], dict[str, dict | None]]] = {}
    for iid, it in plan.items.items():
        rec = snap.get("items", {}).get(iid, {})
        wbase = rec.get("deps_base")
        if (it.kind != "build" or sts[iid] not in graph.ACTIVE or not wbase
                or rec.get("worker") in ("dead", "parked")):
            continue
        want = deps_mod.step_skills(sts[iid])
        told = set(rec.get("deps_told", []))
        worker_account = rec.get("claude_config_dir")
        if not worker_account:
            try:
                worker_account = _worker_config_dir(plan, snap, it,
                                                    rec.get("worktree") or it.repo)
            except EngineError:
                continue  # an unreadable marker cannot identify this worker's account
            if worker_account is None:
                continue
        worker_account = worker_account or _pm_config_dir(plan, snap)
        if worker_account not in worker_scans:
            own_sources = dep_sources(plan, world, worker_account)
            if own_sources is None:
                continue
            worker_scans[worker_account] = own_sources, _dep_snaps(own_sources)
        own_sources, own_snaps = worker_scans[worker_account]
        for s in own_sources:
            cur, wb = own_snaps[s.key], wbase.get(s.key)
            if cur is None or wb is None or deps_mod.same(cur, wb):
                continue
            d = deps_mod.diff(s, wb, cur)
            for name in deps_mod.skills_in(d["classes"]):
                tag = f"{s.key}@{_snap_id(cur)}:{name}"
                if name in want and tag not in told:
                    text = (f"zamu: the {name} skill changed since you started"
                            + _subjects(d["subjects"]) + ". The text you loaded is the old one, "
                            "and invoking the skill again does not reload it. Before your next "
                            f"step that uses {name}, read {deps_mod.skill_path(s, cur, name)}.")
                    tells.append((iid, tag, text))

    wake: list[str] = pm_wake
    quiet: list[str] = []
    if dd and pm_scan:
        with store.transaction(plan_dir) as doc:
            live = doc.get("deps")
            if (live and live.get("at") == dd.get("at") and
                    live.get("config_dir") == dd.get("config_dir") and
                    _pm_config_dir(plan, doc) == account):
                drop: set[str] = set()
                for key, (prev, cur, rec) in updates.items():
                    if live["seen"].get(key) != prev:
                        drop.add(key)  # another pass got here first and reported it
                        continue
                    live["seen"][key] = cur
                    if rec is None:
                        live["changes"].pop(key, None)
                    else:
                        live["changes"][key] = rec
                was = set(live.get("unreadable", []))
                drop |= (unread - set(dd.get("unreadable", []))) & was  # already said
                # Clear only what this pass saw go from unreadable to readable, so a stale scan
                # cannot erase a notice a newer pass gave; and forget keys no longer in play
                # (a repaired plugin record's `plugin:?`).
                cleared = readable & set(dd.get("unreadable", []))
                in_play = {s.key for s in sources} | set(live.get("base", {}))
                live["unreadable"] = sorted(((was | unread) - cleared) & in_play)
                wake += [ln for k, ln in wake_k if k not in drop]
                quiet = [ln for k, ln in quiet_k if k not in drop]
                if pm_notices is not None:
                    pm_notices.extend((ln, k, deps_mod.notice_id(snaps.get(k)))
                                      for k, ln in wake_k if k not in drop)
        for line in wake + quiet:
            _event(plan_dir, now, "", "deps", line=line)
    for iid, tag, text in tells:
        try:
            tell(plan, plan_dir, world, iid, text)
        except EngineError:
            continue  # tried again next pass, as owed PR news is
        with store.transaction(plan_dir) as doc:
            r = doc.setdefault("items", {}).setdefault(iid, {})
            r["deps_told"] = sorted(set(r.get("deps_told", [])) | {tag})
        wake.append(f"tools: told {iid} its {tag.rpartition(':')[2]} skill changed")
    return wake, quiet


def deps_line(doc: dict[str, Any]) -> str:
    """The board's `tools:` line, or empty when nothing changed since the PM's baseline."""
    dd = doc.get("deps") or {}
    if dd.get("account_notice"):
        return dd["account_notice"]
    changes = dd.get("changes") or {}
    unread = dd.get("unreadable") or []
    if not changes and not unread:
        return ""
    out = []
    if changes:
        out.append(f"{len(changes)} changed since PM start ({deps_mod.merge_describe(changes)})")
    if unread:
        out.append(f"{len(unread)} unreadable")
    return "; ".join(out)
