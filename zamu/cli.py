"""The `zamu` command. Argument parsing and printing only; the logic is in `engine`."""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import subprocess
import sys
from pathlib import Path

from . import config, engine, plan_admit, render, store
from .config import ConfigError
from .launch import LaunchError
from .oracles import OracleError
from .plan import PlanError, load

TEMPLATE = '''# zamu plan. Edit freely; `zamu check` validates, `zamu board` shows state.
# Items: kind = "build" (a worker does it), "decision" (the user decides), "external" (waits
# on the world). Oracles: "pr:owner/repo#N", "cmd:<shell>", "file:<path>", "manual".

[plan]
name = "{name}"
# due = 2026-11-17            # inherited by items without their own due date
# common_brief = "briefs/common.md"
# max_workers = 2             # can only lower the machine's cap

# [items.example]
# title = "What this item delivers"
# kind = "build"
# repo = "/abs/path/to/repo"
# topic = "example"           # worktree and branch name; default the id
# depends_on = []
# oracle = "pr:owner/repo#1"
# brief = "briefs/example.md"
# estimate = "3d"
'''

PM_TEMPLATE = '''# PM brief: plan {name}

You are the project manager for this plan. This file is your standing brief; update it when the plan's role, peers, or rules change so a fresh session can take over.

## First

1. Load the `zamu` skill and run `zamu addendum`. Read `skills/zamu/DESIGN.md` in the zamu repository for the decisions behind the tool.
2. Run `zamu attach --plan {name} --repo <your project repo> --target <this session's id or name>`.
3. Run `zamu pulse --plan {name}` and act on its attention lines.

## Plan {name}

Describe the plan's purpose, current priorities, critical path, and decisions already made. Keep facts needed by the next PM on disk in the plan and its briefs.

## Peers and standing rules

List the sessions and repositories this PM coordinates with. Record rules for review, merges, approvals, and outside communication here or with `zamu rules`.

## Operations

Watch worker reports, check exit conditions, relay review findings, and keep the plan's owned documents current. Use `zamu board --plan {name}` for the compact state. The watcher launches approved work and calls attention to changes; the PM handles judgement.
'''


def _tmux_session() -> str:
    if not os.environ.get("TMUX"):
        return ""
    try:
        r = subprocess.run(["tmux", "display-message", "-p", "#S"], capture_output=True,
                           text=True, timeout=5)
        return r.stdout.strip() if r.returncode == 0 else ""
    except (OSError, subprocess.TimeoutExpired):
        return ""


def _pane_exists(pane: str) -> bool | None:
    """Whether tmux lists this pane, or None when tmux could not be asked."""
    try:
        panes = subprocess.run(["tmux", "list-panes", "-a", "-F", "#{pane_id}"],
                               capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return pane in panes.stdout.splitlines() if panes.returncode == 0 else None


def _pane_has_session(pane: str, sid: str) -> bool | None:
    """Does a process in this pane carry `sid`? A present pane without an id proves no owner."""
    exists = _pane_exists(pane)
    if exists is not True:
        return exists
    if not sid:
        return None
    try:
        r = subprocess.run(["tmux", "display-message", "-p", "-t", pane, "#{pane_pid}"],
                           capture_output=True, text=True, timeout=5)
        if r.returncode != 0:
            return None
        root = int(r.stdout.strip())
        ps = subprocess.run(["ps", "-eo", "pid=,ppid=,args="], capture_output=True, text=True,
                            timeout=5)
        if ps.returncode != 0:
            return None
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return None
    kids: dict[int, list[tuple[int, str]]] = {}
    for line in ps.stdout.splitlines():
        parts = line.split(None, 2)
        if len(parts) >= 2 and parts[0].isdigit() and parts[1].isdigit():
            kids.setdefault(int(parts[1]), []).append((int(parts[0]), parts[2] if len(parts) > 2 else ""))
    args_of = {pid: a for v in kids.values() for pid, a in v}
    todo, seen = [root], set()
    while todo:
        pid = todo.pop()
        if pid in seen:
            continue
        seen.add(pid)
        if sid in args_of.get(pid, ""):
            return True
        todo.extend(c for c, _ in kids.get(pid, []))
    return False


def _pane_activity(pane: str) -> float | None:
    try:
        r = subprocess.run(["tmux", "display-message", "-p", "-t", pane, "#{window_activity}"],
                           capture_output=True, text=True, timeout=5)
        return float(r.stdout.strip()) if r.returncode == 0 and r.stdout.strip() else None
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return None


def _pane_capture(pane: str) -> str | None:
    if not pane:
        return None
    try:
        r = subprocess.run(["tmux", "capture-pane", "-p", "-e", "-t", pane], capture_output=True,
                           text=True, timeout=5)
        return r.stdout if r.returncode == 0 else None
    except (OSError, UnicodeError, subprocess.TimeoutExpired):
        return None


def _pane_send(pane: str, text: str | None) -> bool:
    """Type literal doorbell text, or press one Enter after ownership was checked."""
    argv = (["tmux", "send-keys", "-t", pane, "-l", "--", text] if text is not None else
            ["tmux", "send-keys", "-t", pane, "Enter"])
    try:
        return subprocess.run(argv, capture_output=True, text=True, timeout=5).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def _pane_pids() -> list[int] | None:
    try:
        r = subprocess.run(["tmux", "list-panes", "-a", "-F", "#{pane_pid}"], capture_output=True,
                           text=True, timeout=5)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if r.returncode != 0:
        # No server at all means no panes; any other failure means we could not look.
        return [] if "no server running" in r.stderr else None
    try:
        return [int(x) for x in r.stdout.split()]
    except ValueError:
        return None


def _pane_pid(pane: str) -> int | None:
    try:
        r = subprocess.run(["tmux", "display-message", "-p", "-t", pane, "#{pane_pid}"],
                           capture_output=True, text=True, timeout=5)
        return int(r.stdout.strip()) if r.returncode == 0 else None
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return None


def _pane_cwd(pane: str) -> str | None:
    try:
        r = subprocess.run(["tmux", "display-message", "-p", "-t", pane,
                            "#{pane_current_path}"], capture_output=True, text=True, timeout=5)
        return r.stdout.strip() if r.returncode == 0 and r.stdout.strip() else None
    except (OSError, UnicodeError, subprocess.TimeoutExpired):
        return None


def _codex_session(tree: str, since: str) -> str | None:
    """Find one Codex rollout started in this worktree after zamu launched it."""
    import datetime as dt
    try:
        start = dt.datetime.fromisoformat(since)
    except ValueError:
        return None
    root = Path(os.environ.get("CODEX_HOME", "~/.codex")).expanduser() / "sessions"
    matches = set()
    try:
        for path in root.rglob("*.jsonl"):
            if dt.datetime.fromtimestamp(path.stat().st_mtime, dt.timezone.utc) < start:
                continue
            with path.open() as f:
                row = json.loads(f.readline())
            if row.get("type") != "session_meta":
                continue
            meta = row.get("payload", {})
            created = dt.datetime.fromisoformat(meta.get("timestamp", ""))
            if meta.get("cwd") == tree and created >= start:
                matches.add(meta.get("id") or meta.get("session_id"))
    except (OSError, ValueError, json.JSONDecodeError):
        return None
    matches.discard(None)
    return next(iter(matches)) if len(matches) == 1 else None


def world() -> engine.World:
    from . import budgets, procs
    return engine.World(tmux_session=_tmux_session, pane_exists=_pane_exists,
                        pane_has_session=_pane_has_session,
                        scan=procs.scan, pane_activity=_pane_activity, pane_capture=_pane_capture,
                        pane_send=_pane_send,
                        pane_pids=_pane_pids,
                        pane_pid=_pane_pid,
                        pane_cwd=_pane_cwd,
                        codex_session=_codex_session,
                        budget_run=budgets.run)


def _load(args):
    d = config.resolve_plan_dir(args.plan)
    return load(d / "plan.toml", name=d.name), d


def cmd_init(args) -> int:
    target = config.plans_dir() / args.name
    if target.exists() or target.is_symlink():
        raise ConfigError(f"a plan named {args.name!r} already exists at {target}.")
    d = Path(args.dir).expanduser().resolve() if args.dir else target
    d.mkdir(parents=True, exist_ok=True)
    (d / "briefs").mkdir(exist_ok=True)
    if not (d / "plan.toml").exists():
        (d / "plan.toml").write_text(TEMPLATE.format(name=args.name))
    if not (d / "pm.md").exists():
        (d / "pm.md").write_text(PM_TEMPLATE.format(name=args.name))
    if args.dir:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.symlink_to(d, target_is_directory=True)
    print(f"plan {args.name}: {d / 'plan.toml'}")
    return 0


def cmd_plans(args) -> int:
    for n in config.known_plans():
        print(f"{n}  {(config.plans_dir() / n).resolve()}")
    return 0


def cmd_priority(args) -> int:
    actor = config.env("USER") or os.environ.get("USER") or engine.user_name()
    if args.reserve:
        plan, number = args.reserve
        if args.name is not None or args.value is not None:
            raise ConfigError("set a priority or a reserve in one command, not both.")
        try:
            slots = int(number)
        except ValueError:
            raise ConfigError("reserve must be non-negative integer slots.") from None
        config.set_plan_weight(plan, slots, reserve_slots=True, who=actor)
    elif args.name is not None:
        if args.value is None:
            raise ConfigError("give an integer priority after the plan name.")
        config.set_plan_weight(args.name, int(args.value), who=actor)
    cfg = config.load()
    names = sorted(set(config.known_plans()) | set(cfg.priority) | set(cfg.reserve),
                   key=lambda name: (-cfg.priority.get(name, 0), name))
    for name in names:
        print(f"{name}: priority {cfg.priority.get(name, 0)}, reserve {cfg.reserve.get(name, 0)}")
    return 0


def cmd_check(args) -> int:
    plan, d = _load(args)
    print(f"plan {plan.name} OK: {len(plan.items)} items, {d / 'plan.toml'}")
    return 0


def cmd_board(args) -> int:
    plan, d = _load(args)
    cfg = config.load()
    engine.refresh_idle_workers(plan, d, world())
    doc = store.read(d)
    now = engine.utcnow()
    if args.json:
        print(json.dumps(render.summary(plan, doc, cfg, now), indent=1, default=str))
    else:
        sys.stdout.write(render.board(plan, doc, cfg, now))
    return 0


def cmd_portfolio(args) -> int:
    from . import portfolio, procs
    w = world()
    w.scan = procs.sample_cpu
    data = portfolio.snapshot(config.load(), w)
    print(json.dumps(data, indent=1, default=str) if args.json else portfolio.board(data), end="" if not args.json else "\n")
    return 0


def cmd_feedback(args) -> int:
    from . import feedback
    if args.list:
        since = None
        if args.since:
            try:
                since = dt.datetime.fromisoformat(args.since)
                if since.tzinfo is None:
                    since = since.replace(tzinfo=dt.timezone.utc)
            except ValueError:
                raise ConfigError("--since must be an ISO date or datetime") from None
        for row in feedback.list_feedback(since):
            who = row.get("name") or row.get("pane") or "?"
            print(f"{row['t']} {row.get('plan') or '-'} {who}: {row.get('text', '')}")
    else:
        if not args.plan or not args.text or not args.text.strip():
            raise ConfigError("feedback needs --plan <plan> and text, or --list")
        pane = os.environ.get("TMUX_PANE", "")
        name = os.environ.get("ZAMU_SESSION_NAME") or os.environ.get("CLAUDE_SESSION_NAME", "")
        if not name and pane:
            try:
                result = subprocess.run(["tmux", "display-message", "-p", "-t", pane,
                                         "#{window_name}"], capture_output=True, text=True,
                                        timeout=5)
                if result.returncode == 0:
                    name = result.stdout.strip()
            except (OSError, subprocess.TimeoutExpired):
                pass
        feedback.add(args.plan, args.text, dt.datetime.now(dt.timezone.utc),
                     pane=pane, name=name)
        print("feedback recorded")
    return 0


def cmd_dashboard(args) -> int:
    from . import portfolio, procs
    scope = None if args.all else _load(args)[0].name
    w = world()
    w.scan = procs.sample_cpu
    data = portfolio.snapshot(config.load(), w, dashboard=True)
    sys.stdout.write(portfolio.dashboard(data, scope))
    return 0


def cmd_pulse(args) -> int:
    plan, d = _load(args)
    cfg = config.load()
    w = world()
    res = engine.pulse(plan, d, cfg, w)
    wake, quiet = engine.dep_pass(plan, d, w)
    for c in res["changes"] + wake + quiet:
        print(f"* {c}")
    for r in res.get("rounds", []):
        print(f"round: {r}")
    sys.stdout.write(render.board(plan, store.read(d), cfg, w.now()))
    return 0


def cmd_launch(args) -> int:
    plan, d = _load(args)
    cfg = config.load()
    w = world()
    ids = list(args.items)
    override = (args.admit_override or "").strip()
    if args.ready:
        selected, reasons = engine.ready_launch_plan(plan, d, cfg, w)
        ids += [i for i in selected if i not in ids]
        if selected and args.go and not args.items and plan.admit and not override:
            reading = engine.plan_admit(plan, d, w)
            if plan_admit.held(reading):
                for iid in selected + list(reasons):
                    print(f"# {iid}: admit hook held: {plan_admit.describe(reading)}")
                return 0
        for iid, reason in reasons.items():
            if iid not in ids:
                print(f"# {iid}: {reason}")
    if not ids:
        if args.ready and reasons:
            return 0
        doc = store.read(d)
        summary = render.summary(plan, doc, cfg, w.now())
        reasons = [x for x in summary['waiting'] if 'ready, waits' in x]
        caps = [x for x in summary['attention'] if ' cap ' in x and 'held by' in x]
        print("nothing to launch: " + ("; ".join(reasons + caps) if reasons or caps else
                                     "no ready build items, or no free slots."))
        return 0
    gate = ""
    if plan.admit:
        # A dry run asks too, and says what it heard, but still prints the commands: a dry run
        # that refuses hides the very launch it was asked to show (field note 2026-10-13).
        if override and args.go:
            gate = f", admit overridden ({override})"  # an override skips the hook entirely
        else:
            r = engine.plan_admit(plan, d, w)
            gate = (f", admit held ({plan_admit.describe(r)})" if plan_admit.held(r)
                    else ", admit yes") + (f", overridden ({override})" if override else "")
    def show_launch(ln):
        print(f"# {ln.item}: worktree {ln.worktree}, session {ln.session}"
              + (" (resume)" if ln.resume else "")
              + f", tier {ln.tier or 'default'}, model {ln.model or 'default'}"
              + (f", reasoning {ln.reasoning_effort}" if ln.reasoning_effort else "") + gate)
        for s in ln.steps:
            print(s.shell())

    if args.ready and args.go and not args.items:
        for iid in ids:
            try:
                (ln,) = engine.prepare(plan, d, cfg, w, [iid])
                show_launch(ln)
                got = engine.commit_launch(plan, d, cfg, w, ln, admit_override=override)
                print(f"# launched {ln.item} in pane {got.get('pane', '?')}")
            except (engine.EngineError, ConfigError, LaunchError, OSError) as e:
                print(f"# {iid}: {e}")
        return 0

    launches = engine.prepare(plan, d, cfg, w, ids, relaunch=args.relaunch)
    for ln in launches:
        show_launch(ln)
        if args.go:
            got = engine.commit_launch(plan, d, cfg, w, ln, admit_override=override)
            print(f"# launched {ln.item} in pane {got.get('pane', '?')}")
    if not args.go:
        print("# dry run: nothing was executed. Add --go to run these. (The session id is "
              "fresh on each launch.)")
    return 0


def cmd_resume(args) -> int:
    plan, d = _load(args)
    cfg, w = config.load(), world()
    message = args.message_opt or args.message or ""
    ln, = engine.prepare(plan, d, cfg, w, [args.item], parked=True,
                         unblocked=args.unblocked or "")
    got = engine.commit_launch(plan, d, cfg, w, ln,
                               admit_override=(args.admit_override or "").strip(),
                               resume_message=message)
    print(f"resumed {args.item} in pane {got.get('pane', '?')}")
    if message:
        delivered = engine.deliver_resume_messages(plan, d, w)
        print("message delivered through zamu tell" if args.item in delivered else
              "message queued for tracked delivery when the worker is registered")
    return 0


def cmd_admit(args) -> int:
    """Run the plan's admit hook now; exit 0 admits, 75 holds, 2 could not look."""
    plan, d = _load(args)
    if not plan.admit:
        print(f"plan {plan.name} has no admit hook; its launches are admitted.")
        return 0
    r = engine.plan_admit(plan, d, world(), force=True)
    verdict = {"admit": "yes", "held": "held"}.get(r["verdict"], "could not look")
    print(f"admit {verdict}" + (f": {r['reason']}" if r.get("reason") else "")
          + (f"; until {r['until']}" if r.get("until") else "")
          + f" (took {r.get('took', 0):g}s)")
    return {"admit": 0, "held": plan_admit.EXIT_HOLD}.get(r["verdict"], 2)


def cmd_adopt(args) -> int:
    plan, d = _load(args)
    wt = str(Path(args.worktree).expanduser().resolve()) if args.worktree else ""
    print(engine.adopt(plan, d, world(), args.item, args.session or "", args.pane or "", wt,
                       args.note or "", engine=args.engine, wid=args.worker or ""))
    return 0


def cmd_worker(args) -> int:
    plan, d = _load(args)
    if args.action == "add":
        if not args.wid:
            raise ConfigError("`worker add` needs an id.")
        wt = str(Path(args.worktree).expanduser().resolve()) if args.worktree else ""
        print(engine.worker_add(d, world(), args.wid, args.engine, args.session or "",
                                args.pane or "", wt, args.note or ""))
        return 0
    if args.action == "retire":
        if not args.wid:
            raise ConfigError("`worker retire` needs an id.")
        print(engine.worker_retire(plan, d, world(), args.wid, keep_worktree=args.keep_worktree))
        return 0
    if args.action == "park":
        if not args.wid:
            raise ConfigError("`worker park` needs an id.")
        print(engine.worker_park(plan, d, world(), args.wid))
        return 0
    if args.action == "repoint":
        print(engine.worker_repoint(plan, d, world(), args.wid, args.worktree))
        return 0
    engine.refresh_idle_workers(plan, d, world())
    doc = store.read(d)
    ws = doc.get("workers", {})
    if not ws:
        print("no workers registered.")
    for wid, w in ws.items():
        items = ", ".join(w.get("items", [])) or "-"
        where = " ".join(x for x in (w.get("pane", ""), w.get("worktree", "")) if x)
        print(f"{wid}  {w.get('engine', '?')}  {w.get('worker', '-')}  items: {items}  {where}")
    return 0


def cmd_assign(args) -> int:
    plan, d = _load(args)
    print(engine.assign(plan, d, world(), args.item, args.wid, args.note or ""))
    it = plan.items[args.item]
    rec = store.read(d)["items"][args.item]
    from .launch import worker_prompt
    print("# Deliver this brief with `zamu tell " + args.item +
          " <text>` for a Claude or Codex worker, or SendMessage for a subagent:")
    print(worker_prompt(plan, it, rec.get("worktree", ""), False,
                        assignment_setup=rec.get("assignment_setup", "")))
    return 0


def cmd_verify(args) -> int:
    plan, d = _load(args)
    print(engine.verify(plan, d, world(), args.item, ok=args.ok or "", fail=args.fail or ""))
    return 0


def cmd_rules(args) -> int:
    plan, _d = _load(args)
    p = Path(plan.rules)
    if args.add:
        p.parent.mkdir(parents=True, exist_ok=True)
        src = f" ({args.source})" if args.source else ""
        with open(p, "a") as f:
            f.write(f"- {engine.utcnow().date()}{src}: {' '.join(args.add.split())}\n")
        print(f"rule recorded in {p}")
        return 0
    try:
        text = p.read_text()
    except FileNotFoundError:
        text = ""
    print(f"# standing rules for plan {plan.name} ({p})")
    print(text.rstrip() or "(none yet)")
    if plan.owns:
        print("# documents the PM maintains: " + ", ".join(plan.owns))
    return 0


def cmd_report(args) -> int:
    plan, d = _load(args)
    print(engine.report(plan, d, world(), args.item, args.state, args.line,
                        evidence=args.evidence or "", on=args.on or "",
                        claim_pids=args.claim_pids))
    return 0


def cmd_tell(args) -> int:
    plan, d = _load(args)
    text = sys.stdin.read() if args.text == "-" else args.text
    print(engine.tell(plan, d, world(), args.item_or_wid, text))
    return 0


def cmd_mark(args) -> int:
    plan, d = _load(args)
    print(engine.mark(plan, d, world(), args.item, args.state, args.note or "",
                      evidence=args.evidence or ""))
    return 0


def cmd_attach(args) -> int:
    _plan, d = _load(args)
    target = args.target or os.environ.get("TMUX_PANE", "")
    if not target:
        raise ConfigError("give --target: this session's name, pane or session id, as "
                          "session-coord msg accepts it.")
    repo = str(Path(args.repo or os.getcwd()).expanduser().resolve())
    w = world()
    print(engine.attach(d, w, repo, target, os.environ.get("TMUX_PANE", ""), _tmux_session()))
    print(engine.dep_baseline(_plan, d, w, why="attach"))
    return 0


def cmd_pm(args) -> int:
    d = config.resolve_plan_dir(args.name)
    plan = load(d / "plan.toml", name=d.name)
    if args.action == "rebaseline":
        print(engine.dep_baseline(plan, d, world(), why="rebaseline"))
        return 0
    cfg = config.load()
    w = world()
    ln = engine.prepare_pm(plan, d, cfg, w, args.action, args.tmux_session or "")
    for step in ln.steps:
        print(step.shell())
    if args.go:
        got = engine.commit_pm(plan, d, cfg, w, ln, args.action)
        print(f"# started PM for {plan.name} in pane {got.get('pane', '?')}")
        print("# " + engine.dep_baseline(plan, d, w, why=args.action))
    else:
        print("# dry run: nothing was executed. Add --go to start a fresh PM.")
    return 0


def cmd_show(args) -> int:
    plan, d = _load(args)
    if args.item not in plan.items:
        raise PlanError(f"no item {args.item!r}.")
    sys.stdout.write(render.show(plan, store.read(d), args.item, store.events(d, args.item),
                                 config.load()))
    return 0


def cmd_prs(args) -> int:
    from . import graph, prwatch
    plan, d = _load(args)
    if args.ack:
        print(engine.pr_ack(plan, d, world(), args.ack))
        return 0
    if args.check:
        for line in engine.pr_check(plan, d, config.load(), world()):
            print(line)
    doc = store.read(d)
    lines = prwatch.listing(plan, doc, graph.states(plan, doc))
    print("\n".join(lines) if lines else "no pull requests watched.")
    return 0


def cmd_reap(args) -> int:
    plan, d = _load(args)
    lines = engine.reap(plan, d, config.load(), world(), args.go)
    print("\n".join(lines) if lines else "no leftover processes.")
    if lines and not args.go and any(l.startswith("would kill") for l in lines):
        print("# dry run: nothing was killed. Add --go to kill the ones marked 'would kill'.")
    return 0


def cmd_watch(args) -> int:
    from . import watch
    try:
        if args.dry_run:
            ticks = watch.dry_run(args.plan, config.load(), world)
            for t in ticks:
                print(f"{t.plan}: {'skipped' if t.skipped else 'checked'}"
                      + (f"; errors: {'; '.join(t.errors)}" if t.errors else ""))
            return 1 if any(t.errors for t in ticks) else 0
        return watch.run(args.plan, args.interval, args.oracle_interval, args.once,
                         args.exit_on_news, world)
    except watch.AlreadyRunning as e:
        print(f"zamu: {e}", file=sys.stderr)
        return 75


def _systemctl(*a: str) -> tuple[int, str]:
    try:
        r = subprocess.run(["systemctl", "--user", *a], capture_output=True, text=True, timeout=30)
        return r.returncode, (r.stdout + r.stderr).strip()
    except (OSError, subprocess.TimeoutExpired) as e:
        return 127, str(e)


def cmd_service(args) -> int:
    from . import watch
    root = Path(__file__).resolve().parents[1]
    env = {k: os.environ[k] for k in watch.SERVICE_ENV if os.environ.get(k)}
    shim, shim_body, unit, unit_body = watch.service_files(root, env)
    if args.action == "install":
        if args.dry_run:
            print(f"# {shim}\n{shim_body}\n# {unit}\n{unit_body}")
            return 0
        shim.parent.mkdir(parents=True, exist_ok=True)
        shim.write_text(shim_body)
        shim.chmod(0o755)
        unit.parent.mkdir(parents=True, exist_ok=True)
        unit.write_text(unit_body)
        for step in (("daemon-reload",), ("enable", "--now", watch.UNIT)):
            rc, out = _systemctl(*step)
            if rc != 0:
                print(f"zamu: systemctl --user {' '.join(step)} failed: {out}\nWithout systemd, "
                      "run `zamu watch` yourself, or from a PM session as a background task with "
                      "--exit-on-news.", file=sys.stderr)
                return 2
        print(f"installed and started {watch.UNIT}; it runs {shim} watch")
        return 0
    if args.action == "uninstall":
        _systemctl("disable", "--now", watch.UNIT)
        for p in (unit, shim):
            if p.exists():
                p.unlink()
        _systemctl("daemon-reload")
        print(f"removed {watch.UNIT}")
        return 0
    rc, out = _systemctl("is-active", watch.UNIT)
    print(f"{watch.UNIT}: {out or 'unknown'}")
    logf = config.home() / "watch.log"
    if logf.exists():
        print("\n".join(logf.read_text().splitlines()[-5:]))
    return 0 if out == "active" else 3


def cmd_addendum(args) -> int:
    p = config.addendum_path()
    try:
        sys.stdout.write(p.read_text())
    except FileNotFoundError:
        pass
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="zamu", description="Hold a cross-repo plan, launch "
                                "worker sessions when dependencies clear, watch them, escalate.")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("budget", help="probe Codex, OpenRouter, or Claude account headroom")

    def plan_arg(sp):
        sp.add_argument("--plan", help="plan name or path (default $ZAMU_PLAN, or the only plan)")

    s = sub.add_parser("init", help="create a plan")
    s.add_argument("name")
    s.add_argument("--dir", help="keep the plan here (e.g. in a private repo); linked by name")
    s.set_defaults(func=cmd_init)
    s = sub.add_parser("plans", help="list plans")
    s.set_defaults(func=cmd_plans)
    s = sub.add_parser("priority", help="show or set box-level plan priority and slot reserves")
    s.add_argument("name", nargs="?", help="plan to prioritize")
    s.add_argument("value", nargs="?", type=int, help="integer priority; higher goes first")
    s.add_argument("--reserve", nargs=2, metavar=("PLAN", "SLOTS"),
                   help="set a plan's slot reserve")
    s.set_defaults(func=cmd_priority)
    s = sub.add_parser("check", help="validate the plan file")
    plan_arg(s)
    s.set_defaults(func=cmd_check)
    s = sub.add_parser("board", help="the compact status a waking PM reads")
    plan_arg(s)
    s.add_argument("--json", action="store_true")
    s.set_defaults(func=cmd_board)
    s = sub.add_parser("portfolio", help="one compact board across all plans")
    s.add_argument("--json", action="store_true")
    s.set_defaults(func=cmd_portfolio)
    s = sub.add_parser("feedback", help="record or list field observations")
    s.add_argument("--plan", help="plan related to this observation")
    s.add_argument("--list", action="store_true", help="list feedback")
    s.add_argument("--since", help="show feedback since an ISO date or datetime")
    s.add_argument("text", nargs="?", help="observation to record")
    s.set_defaults(func=cmd_feedback)
    s = sub.add_parser("dashboard", help="Daniel's on-demand terminal status")
    plan_arg(s)
    s.add_argument("--all", action="store_true", help="show detail for every plan")
    s.set_defaults(func=cmd_dashboard)
    s = sub.add_parser("pulse", help="check oracles and workers, escalate, then print the board")
    plan_arg(s)
    s.set_defaults(func=cmd_pulse)
    s = sub.add_parser("launch", help="start workers (dry run unless --go)")
    plan_arg(s)
    s.add_argument("items", nargs="*")
    s.add_argument("--ready", action="store_true", help="fill free slots from the ready set")
    s.add_argument("--relaunch", action="store_true",
                   help="resume a dead worker's own conversation in a new window")
    s.add_argument("--go", action="store_true", help="execute; without it, only print")
    s.add_argument("--admit-override", metavar="WHY",
                   help="skip the plan's admit hook for this launch, when the user directs it; logged")
    s.set_defaults(func=cmd_launch)
    s = sub.add_parser("resume", help="resume a parked worker in its saved conversation")
    plan_arg(s)
    s.add_argument("item")
    s.add_argument("message", nargs="?", help="message to deliver through zamu tell once the worker is up")
    s.add_argument("--message", dest="message_opt", help="message to deliver after resume, in any argument order")
    s.add_argument("--unblocked", metavar="WHY", help="PM says an unlabelled or unfiled wait is over")
    s.add_argument("--admit-override", metavar="WHY",
                   help="skip the plan's admit hook for this resume, when the user directs it; logged")
    s.set_defaults(func=cmd_resume)
    s = sub.add_parser("admit", help="run the plan's admit hook now and print its verdict")
    plan_arg(s)
    s.set_defaults(func=cmd_admit)
    s = sub.add_parser("adopt", help="take on a worker that was started by hand")
    plan_arg(s)
    s.add_argument("item")
    s.add_argument("--session", help="the worker's claude session id "
                   "(`session-coord board --repo <repo> --json` lists it); none for other engines")
    s.add_argument("--engine", default="claude", help="claude, codex, subagent, ...")
    s.add_argument("--worker", help="worker id (default: the item id)")
    s.add_argument("--pane", help="its tmux pane, e.g. %%140")
    s.add_argument("--worktree", help="where it works (default <repo>/.worktrees/<topic>)")
    s.add_argument("--note")
    s.set_defaults(func=cmd_adopt)
    s = sub.add_parser("report", help="a worker reports progress")
    plan_arg(s)
    s.add_argument("item")
    s.add_argument("state", choices=engine.REPORT_STATES)
    s.add_argument("line")
    s.add_argument("--evidence", help="where the proof lives: a path, a URL, a run id")
    s.add_argument("--on", help="waiting target: file path, ask id, pm, file:<path>, or ask:<id>")
    s.add_argument("--claim-pid", dest="claim_pids", type=int, action="append", default=[],
                   metavar="PID", help="claim a detached process for this worker (repeatable)")
    s.set_defaults(func=cmd_report)
    s = sub.add_parser("tell", help="message a recorded worker through session-coord")
    plan_arg(s)
    s.add_argument("item_or_wid", help="item id or worker id")
    s.add_argument("text", help="message to deliver, or - to read stdin")
    s.set_defaults(func=cmd_tell)
    s = sub.add_parser("mark", help="close a manual item, abandon one, or reset it")
    plan_arg(s)
    s.add_argument("item")
    s.add_argument("state", choices=engine.MARK_STATES)
    s.add_argument("--note")
    s.add_argument("--evidence", help="where the proof lives, when marking done")
    s.set_defaults(func=cmd_mark)
    s = sub.add_parser("attach", help="tell zamu where the PM session is, so reports wake it")
    plan_arg(s)
    s.add_argument("--repo", help="the PM session's project (default cwd)")
    s.add_argument("--target", help="the PM session's name, pane or id (default $TMUX_PANE)")
    s.set_defaults(func=cmd_attach)
    s = sub.add_parser("pm", help="start or restart a plan's project manager")
    pm = s.add_subparsers(dest="action", required=True)
    for action in ("start", "restart"):
        ps = pm.add_parser(action, help="open a fresh PM window (dry run unless --go)")
        ps.add_argument("name", help="plan name or path")
        ps.add_argument("--tmux-session", help="tmux session for the new PM window")
        ps.add_argument("--go", action="store_true", help="execute the printed command")
        ps.set_defaults(func=cmd_pm)
    ps = pm.add_parser("rebaseline", help="record the current tool versions as what the PM "
                                          "runs on, after acting on a tools change")
    ps.add_argument("name", help="plan name or path")
    ps.set_defaults(func=cmd_pm)
    s = sub.add_parser("prs", help="watched pull requests: what was last seen, and open changes")
    plan_arg(s)
    s.add_argument("--check", action="store_true", help="read every watched PR now")
    s.add_argument("--ack", metavar="PR|ITEM|all",
                   help="take a handled PR change off the board")
    s.set_defaults(func=cmd_prs)
    s = sub.add_parser("show", help="one item in full, with its recent events")
    plan_arg(s)
    s.add_argument("item")
    s.set_defaults(func=cmd_show)
    s = sub.add_parser("worker", help="register an agent someone else started, or list workers")
    plan_arg(s)
    ws = s.add_subparsers(dest="action", required=True)
    for action in ("add", "list", "retire", "park", "repoint"):
        w = ws.add_parser(action)
        w.add_argument("--plan", default=argparse.SUPPRESS,
                       help="plan name or path (default $ZAMU_PLAN, or the only plan)")
        if action != "list":
            w.add_argument("wid")
        if action == "add":
            w.add_argument("--engine", default="claude", help="claude, codex, subagent, ...")
            w.add_argument("--session", help="a claude session id, for liveness via session-coord")
            w.add_argument("--pane", help="its tmux pane, for liveness via tmux")
            w.add_argument("--worktree")
            w.add_argument("--note")
        if action == "retire":
            w.add_argument("--keep-worktree", action="store_true",
                           help="retire the worker without removing its worktree")
        if action == "repoint":
            w.add_argument("--worktree", required=True,
                           help="moved linked worktree, after updating the item's repo in plan.toml")
        w.set_defaults(func=cmd_worker)
    s = sub.add_parser("assign", help="give an item to a registered worker; prints its brief")
    plan_arg(s)
    s.add_argument("item")
    s.add_argument("wid")
    s.add_argument("--note")
    s.set_defaults(func=cmd_assign)
    s = sub.add_parser("verify", help="re-establish a done item's evidence (after a pin moved)")
    plan_arg(s)
    s.add_argument("item")
    g = s.add_mutually_exclusive_group()
    g.add_argument("--ok", metavar="EVIDENCE", help="a check run elsewhere passed; where its proof is")
    g.add_argument("--fail", metavar="WHY", help="it no longer holds: reopen the item")
    s.set_defaults(func=cmd_verify)
    s = sub.add_parser("rules", help="the plan's standing rules, or --add one the user just set")
    plan_arg(s)
    s.add_argument("--add", metavar="TEXT")
    s.add_argument("--source", help="where the rule came from, e.g. the ask id it answered")
    s.set_defaults(func=cmd_rules)
    s = sub.add_parser("reap", help="list leftover processes; kill those no live worker owns "
                       "(dry run unless --go)")
    plan_arg(s)
    s.add_argument("--go", action="store_true")
    s.set_defaults(func=cmd_reap)
    s = sub.add_parser("watch", help="the mechanical loop: pulse, autolaunch, wake PMs only "
                       "with news (all plans unless --plan)")
    plan_arg(s)
    s.add_argument("--interval", type=float, default=100.0, help="seconds between ticks")
    s.add_argument("--oracle-interval", type=float, default=300.0,
                   help="seconds between oracle and pin checks, which may call gh or git")
    s.add_argument("--once", action="store_true", help="one tick, print any news, exit")
    s.add_argument("--dry-run", action="store_true",
                   help="one read-only quiet pass on a copy of current plan state; deliver nothing")
    s.add_argument("--exit-on-news", action="store_true",
                   help="print the news and exit instead of messaging the PM: for a PM running "
                        "this as a background task")
    s.set_defaults(func=cmd_watch)
    s = sub.add_parser("service", help="run `zamu watch` as a systemd user service")
    s.add_argument("action", choices=["install", "uninstall", "status"])
    s.add_argument("--dry-run", action="store_true", help="print the files install would write")
    s.set_defaults(func=cmd_service)
    s = sub.add_parser("addendum", help="print this machine's local rules for the skill")
    s.set_defaults(func=cmd_addendum)
    return p


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if argv[:1] == ["budget"]:
        from .budget_probes import main as budget_main
        return budget_main(argv[1:])
    if argv[:2] == ["pm", "--rebaseline"]:
        argv = ["pm", "rebaseline", *argv[2:]]  # the spelling the dep-drift brief used
    args = build_parser().parse_args(argv)
    try:
        return args.func(args)
    except (PlanError, ConfigError, OracleError, engine.EngineError, LaunchError,
            store.StoreError) as e:
        print(f"zamu: {e}", file=sys.stderr)
        return 2
    except TimeoutError as e:
        print(f"zamu: {e}", file=sys.stderr)
        return 75
