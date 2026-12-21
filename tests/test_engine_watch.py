"""Leftover processes and quiet panes, as the board reports them."""

from __future__ import annotations

import datetime as dt
from dataclasses import replace
from pathlib import Path

from zamu import cli, engine, render, store
from zamu.config import Config
from zamu.coord import Coord
from zamu.plan import parse
from zamu.procs import Proc

class NoCoord(Coord):
    def live_sessions(self, repo):
        return None

    def ask_add(self, *a, **k):
        return True, "ok"


T0 = dt.datetime(2026, 10, 12, 12, 0, tzinfo=dt.timezone.utc)
WT = "/r/.worktrees/a"


def _setup(tmp_path):
    plan = parse('[items.a]\ntitle="A"\nkind="build"\nrepo="/r"\noracle="manual"\n'
                 '[items.b]\ntitle="B"\nkind="build"\nrepo="/r"\noracle="manual"\n',
                 tmp_path / "plan.toml")
    w0 = engine.World(now=lambda: T0)
    engine.adopt(plan, tmp_path, w0, "a", "s1", "%5", WT, "")
    with store.transaction(tmp_path) as doc:
        doc["items"]["a"]["ours"] = True
    return plan


def _world(t, ps, activity=None, panes=(), capture=None):
    aged = None if ps is None else [replace(p, age_minutes=60) if not p.age_minutes else p for p in ps]
    return engine.World(coord=NoCoord(), now=lambda: t, scan=lambda: aged,
                        pane_pids=lambda: None if panes is None else list(panes),
                        pane_activity=lambda p: activity, pane_has_session=lambda p, s: True,
                        pane_capture=lambda p: capture)


def test_an_orphaned_suite_is_reported_with_its_idleness_and_owner(tmp_path):
    plan = _setup(tmp_path)
    ps = [Proc(901, 1, WT, 50, 7, "python -m pytest -n 8", ""),
          Proc(902, 77, WT, 3, 8, "claude", "bash")]
    res = engine.pulse(plan, tmp_path, Config(), _world(T0, ps))
    assert res["changes"] == []
    later = T0 + dt.timedelta(minutes=45)
    res = engine.pulse(plan, tmp_path, Config(), _world(later, ps))
    assert res["changes"] == ["leftover pid 901 (a): orphaned, idle 45m"]
    assert engine.pulse(plan, tmp_path, Config(), _world(later, ps))["changes"] == []
    doc = store.read(tmp_path)
    (line,) = [a for a in render.summary(plan, doc, Config(), later)["attention"] if "leftover" in a]
    assert "orphaned, idle 45m" in line or ("idle 45m" in line and "orphaned" in line)
    assert "pids 901" in line and "tell its worker" in line


def test_deleted_worktree_without_an_item_does_not_page_this_plan(tmp_path):
    plan = _setup(tmp_path)
    foreign = Proc(903, 1, "/other/.worktrees/gone (deleted)", 0, 9, "exec bash", "", 60)
    with store.transaction(tmp_path) as doc:
        doc.setdefault("procs", {})[foreign.key] = {"cpu": foreign.cpu,
                                                     "since": T0.timestamp() - 3600}
    res = engine.pulse(plan, tmp_path, Config(), _world(T0, [foreign]))
    assert not any("leftover" in line for line in res["changes"])
    doc = store.read(tmp_path)
    assert doc["leftovers"] == []
    assert not any("leftover" in line for line in
                   render.summary(plan, doc, Config(), T0)["attention"])
    assert any("pid 903 [no item]" in line for line in
               engine.reap(plan, tmp_path, Config(), _world(T0, [foreign]), go=False))


def test_claimed_process_without_a_current_item_pages_its_worker_plan(tmp_path):
    plan = _setup(tmp_path)
    claimed = Proc(904, 1, "/elsewhere", 0, 10, "pytest", "", 60)
    with store.transaction(tmp_path) as doc:
        doc["workers"]["old"] = {"items": [], "worker": "dead",
                                 "claimed_pids": [claimed.key]}
    changes = engine.pulse(plan, tmp_path, Config(), _world(T0, [claimed]))["changes"]
    assert any("leftover pid 904 (no item)" in line for line in changes)


def test_a_scan_that_cannot_look_keeps_the_last_findings(tmp_path):
    plan = _setup(tmp_path)
    with store.transaction(tmp_path) as doc:
        doc["procs"] = {"901:7": {"cpu": 5, "since": T0.timestamp() - 3600}}
    engine.pulse(plan, tmp_path, Config(), _world(T0, [Proc(901, 1, WT, 5, 7, "x", "")]))
    engine.pulse(plan, tmp_path, Config(), _world(T0, None))
    assert len(store.read(tmp_path)["leftovers"]) == 1


def test_a_quiet_pane_is_flagged_unless_the_worker_said_it_is_waiting(tmp_path):
    plan = _setup(tmp_path)
    quiet_since = (T0 - dt.timedelta(minutes=50)).timestamp()
    engine.pulse(plan, tmp_path, Config(), _world(T0, [], quiet_since))
    att = render.summary(plan, store.read(tmp_path), Config(), T0)["attention"]
    assert any(a.startswith("a: pane quiet 50m") for a in att)
    engine.report(plan, tmp_path, _world(T0, []), "a", "waiting", "approve node @x")
    att = render.summary(plan, store.read(tmp_path), Config(), T0)["attention"]
    assert not any("pane quiet" in a for a in att)


def test_trust_dialog_is_attention_on_first_pulse_and_clears_when_it_goes(tmp_path):
    plan = _setup(tmp_path)
    capture = (Path(__file__).parent / "fixtures" / "claude_trust_pane.txt").read_text()
    activity = T0.timestamp()  # no quiet threshold has passed
    engine.pulse(plan, tmp_path, Config(), _world(T0, [], activity, capture=capture))
    att = render.summary(plan, store.read(tmp_path), Config(), T0)["attention"]
    assert "a: trust dialog in pane %5; Claude Code is waiting for folder trust" in att
    assert not any("pane quiet" in line for line in att)

    engine.pulse(plan, tmp_path, Config(), _world(T0, [], activity, capture=None))
    att = render.summary(plan, store.read(tmp_path), Config(), T0)["attention"]
    assert not any("trust dialog" in line for line in att)
    assert not any("pane quiet" in line for line in att)

    engine.pulse(plan, tmp_path, Config(), _world(T0, [], activity, capture="❯ Ready\n"))
    assert not any("trust dialog" in line for line in
                   render.summary(plan, store.read(tmp_path), Config(), T0)["attention"])

    old_activity = (T0 - dt.timedelta(minutes=50)).timestamp()
    engine.pulse(plan, tmp_path, Config(), _world(T0, [], old_activity, capture=capture))
    att = render.summary(plan, store.read(tmp_path), Config(), T0)["attention"]
    assert any("trust dialog in pane %5" in line for line in att)
    assert not any("pane quiet" in line for line in att)

    for _ in range(3):
        engine.pulse(plan, tmp_path, Config(), _world(T0, [], old_activity, capture=None))
        att = render.summary(plan, store.read(tmp_path), Config(), T0)["attention"]
        assert not any("trust dialog" in line for line in att)
        assert any("pane quiet 50m" in line for line in att)


def test_waiting_and_parked_items_do_not_stall(tmp_path):
    plan = _setup(tmp_path)
    old = (T0 - dt.timedelta(hours=5)).isoformat()
    with store.transaction(tmp_path) as doc:
        doc["items"]["a"].update(last_report=old, waiting="Daniel must choose")
        doc["items"].setdefault("b", {}).update(state="parked", last_report=old,
                                                parked={"reason": "waiting on Daniel"})
    doc = store.read(tmp_path)
    assert engine.stalled(plan, doc, Config(), T0) == []
    assert not any("no report" in line for line in
                   render.summary(plan, doc, Config(), T0)["attention"])
    with store.transaction(tmp_path) as doc:
        doc["items"]["a"].pop("waiting")
    assert engine.stalled(plan, store.read(tmp_path), Config(), T0) == ["a"]


def test_quiet_pane_quotes_last_worker_line_from_visible_capture(tmp_path):
    plan = _setup(tmp_path)
    quiet_since = (T0 - dt.timedelta(minutes=50)).timestamp()
    fixture = Path(__file__).parent / "fixtures" / "quiet_pane.txt"
    capture = fixture.read_text().replace(r"\x1b", "\x1b")
    engine.pulse(plan, tmp_path, Config(), _world(T0, [], quiet_since, capture=capture))
    att = render.summary(plan, store.read(tmp_path), Config(), T0)["attention"]
    assert 'a: pane quiet 50m; it may be sitting at a prompt; last visible: "I\'m continuing with the acceptance tests."' in att


def test_unreadable_or_chrome_only_pane_has_no_quote(tmp_path):
    plan = _setup(tmp_path)
    quiet_since = (T0 - dt.timedelta(minutes=50)).timestamp()
    engine.pulse(plan, tmp_path, Config(),
                 _world(T0, [], quiet_since, capture="Worker sentence\n❯ \n"))
    for capture in (None, "❯ Try something\n────────────────\n"):
        engine.pulse(plan, tmp_path, Config(), _world(T0, [], quiet_since, capture=capture))
        att = render.summary(plan, store.read(tmp_path), Config(), T0)["attention"]
        assert "a: pane quiet 50m; it may be sitting at a prompt" in att
        assert not any("last visible:" in a for a in att)


def test_quiet_pane_marks_wrapped_input_as_unsent(tmp_path):
    plan = _setup(tmp_path)
    quiet_since = (T0 - dt.timedelta(minutes=50)).timestamp()
    capture = (Path(__file__).parent / "fixtures" / "codex_unsent_pane.txt").read_text()
    engine.pulse(plan, tmp_path, Config(), _world(T0, [], quiet_since, capture=capture))
    att = render.summary(plan, store.read(tmp_path), Config(), T0)["attention"]
    assert any('last visible: (unsent input: "zamu-prj: Please review' in line for line in att)


def test_pane_capture_reads_visible_screen_only_and_returns_none_on_failure(monkeypatch):
    calls = []

    def run(argv, **kwargs):
        calls.append(argv)
        return type("Result", (), {"returncode": 1, "stdout": "partial"})()

    monkeypatch.setattr(cli.subprocess, "run", run)
    assert cli._pane_capture("%5") is None
    assert calls == [["tmux", "capture-pane", "-p", "-e", "-t", "%5"]]


def test_reap_kills_only_what_no_live_worker_can_own(tmp_path):
    plan = _setup(tmp_path)
    ps = [Proc(901, 1, WT, 5, 7, "pytest", ""),
          Proc(903, 1, "/x/.worktrees/old (deleted)", 5, 9, "pytest", "")]  # orphaned, no pane
    killed = []
    with store.transaction(tmp_path) as doc:
        doc["procs"] = {p.key: {"cpu": p.cpu, "since": T0.timestamp() - 3600} for p in ps}
    lines = engine.reap(plan, tmp_path, Config(), _world(T0, ps), go=False)
    assert [l.split()[0] for l in lines] == ["leave", "would"]
    lines = engine.reap(plan, tmp_path, Config(), _world(T0, ps), go=True,
                        kill=lambda p: killed.append(p.pid) or f"{p.pid} terminated")
    assert killed == [903]


def test_a_live_session_sitting_in_a_deleted_worktree_is_never_reaped(tmp_path):
    """foreman1's catch: an interactive claude whose cwd is a removed worktree."""
    plan = _setup(tmp_path)
    gone = "/x/.worktrees/old (deleted)"
    ps = [Proc(50, 1, "/", 1, 1, "tmux", "systemd"),               # the pane's shell's parent
          Proc(60, 50, gone, 1, 2, "bash", "tmux"),                  # pane process
          Proc(61, 60, gone, 1, 3, "claude --resume x", "bash"),     # live session in it
          Proc(62, 61, gone, 1, 4, "pytest", "claude"),              # its child
          Proc(70, 1, gone, 1, 5, "claude", ""),                     # a claude, even orphaned
          Proc(80, 400, gone, 1, 6, "jshell", "codex"),              # not orphaned
          Proc(90, 1, gone, 1, 7, "jshell", "")]                     # a true leftover
    killed = []
    with store.transaction(tmp_path) as doc:
        doc["procs"] = {p.key: {"cpu": p.cpu, "since": T0.timestamp() - 3600} for p in ps}
    engine.reap(plan, tmp_path, Config(), _world(T0, ps, panes=[60]), go=True,
                kill=lambda p: killed.append(p.pid) or "killed")
    assert killed == [90]
    killed.clear()
    lines = engine.reap(plan, tmp_path, Config(), _world(T0, ps, panes=None), go=True,
                        kill=lambda p: killed.append(p.pid) or "killed")
    assert killed == [] and all(l.startswith("leave") for l in lines)


def test_deleted_live_worker_is_absent_on_its_own_multi_repo_plan(tmp_path, monkeypatch):
    plan = _setup(tmp_path)
    monkeypatch.setenv("ZAMU_HOME", str(tmp_path / "state"))
    other_dir = tmp_path / "state" / "plans" / "other"
    other_dir.mkdir(parents=True)
    (other_dir / "plan.toml").write_text(
        '[items.x]\ntitle="X"\nkind="build"\nrepo="/x"\noracle="manual"\n'
        '[items.y]\ntitle="Y"\nkind="build"\nrepo="/y"\noracle="manual"\n')
    other = parse((other_dir / "plan.toml").read_text(), other_dir / "plan.toml")
    with store.transaction(other_dir) as doc:
        doc["items"]["x"] = {"state": "running", "session": "sid-x", "wid": "sid-x"}
    gone = "/x/.worktrees/gone (deleted)"
    ps = [Proc(70, 1, gone, 1, 5, "sh -c zamu-worker:sid-x", "", 17 / 60),
          Proc(71, 70, gone, 1, 6, "claude --session-id sid-x", "sh", 17 / 60),
          Proc(72, 71, gone, 1, 7, "confer-server", "claude", 17 / 60),
          Proc(73, 72, gone, 1, 8, "mcp-helper", "confer-server", 17 / 60)]
    engine.pulse(plan, tmp_path, Config(), _world(T0, ps))
    assert store.read(tmp_path)["leftovers"] == []
    assert engine.pulse(other, other_dir, Config(), _world(T0, ps))["changes"] == []
    findings = store.read(other_dir)["leftovers"]
    assert findings == []
    summary = render.summary(other, store.read(other_dir), Config(), T0)
    assert not any("worktree" in line or "leftover" in line for line in summary["attention"])
    assert summary["info"] == []
    board = render.board(other, store.read(other_dir), Config(), T0)
    assert "worktree gone" not in board
    assert all("would kill" not in line for line in engine.reap(
        other, other_dir, Config(), _world(T0, ps), False))
    killed = []
    engine.reap(other, other_dir, Config(), _world(T0, ps), True,
                kill=lambda p: killed.append(p.pid) or "killed")
    assert killed == []


def test_deleted_worker_after_retirement_is_attention(tmp_path):
    plan = _setup(tmp_path)
    gone = WT + " (deleted)"
    ps = [Proc(70, 1, gone, 1, 5, "sh -c zamu-worker:s1", "", 60),
          Proc(71, 70, gone, 1, 6, "claude --session-id s1", "sh", 60),
          Proc(72, 71, gone, 1, 7, "confer-server", "claude", 60)]
    with store.transaction(tmp_path) as doc:
        doc["items"]["a"]["state"] = "done"
        doc["workers"]["a"]["worker"] = "retired"
        doc["procs"] = {p.key: {"cpu": p.cpu, "since": T0.timestamp() - 3600} for p in ps}
    engine.pulse(plan, tmp_path, Config(), _world(T0, ps))
    summary = render.summary(plan, store.read(tmp_path), Config(), T0)
    assert any("leftover" in line and "pids 70 71 72" in line for line in summary["attention"])
    assert summary["info"] == []


def test_orphan_from_live_workers_deleted_worktree_stays_attention(tmp_path):
    plan = _setup(tmp_path)
    gone = WT + " (deleted)"
    ps = [Proc(70, 1, gone, 1, 5, "sh -c zamu-worker:s1", "", 60),
          Proc(71, 70, gone, 1, 6, "claude --session-id s1", "sh", 60),
          Proc(72, 1, gone, 1, 7, "confer-server", "", 60)]
    with store.transaction(tmp_path) as doc:
        doc["procs"] = {p.key: {"cpu": p.cpu, "since": T0.timestamp() - 3600} for p in ps}
    engine.pulse(plan, tmp_path, Config(), _world(T0, ps))
    summary = render.summary(plan, store.read(tmp_path), Config(), T0)
    assert summary["info"] == []
    assert any("leftover" in line and "pids 72" in line for line in summary["attention"])


def test_another_plans_worker_child_is_not_our_leftover(tmp_path, monkeypatch):
    plan = _setup(tmp_path)
    monkeypatch.setenv("ZAMU_HOME", str(tmp_path / "state"))
    other_dir = tmp_path / "state" / "plans" / "other"
    other_dir.mkdir(parents=True)
    (other_dir / "plan.toml").write_text(
        '[items.x]\ntitle="X"\nkind="build"\nrepo="/x"\noracle="manual"\n')
    with store.transaction(other_dir) as doc:
        doc["items"]["x"] = {"state": "running", "session": "sid-x"}
    gone = WT + " (deleted)"
    ps = [Proc(71, 1, "/x", 1, 6, "claude --session-id sid-x", "", 60),
          Proc(72, 71, gone, 1, 7, "confer-server", "claude", 60)]
    with store.transaction(tmp_path) as doc:
        doc["procs"] = {p.key: {"cpu": p.cpu, "since": T0.timestamp() - 3600} for p in ps}
    engine.pulse(plan, tmp_path, Config(), _world(T0, ps))
    assert store.read(tmp_path)["leftovers"] == []
    assert engine.reap(plan, tmp_path, Config(), _world(T0, ps), False) == []


def test_live_worker_pane_and_session_processes_never_become_findings(tmp_path):
    plan = _setup(tmp_path)
    gone = WT + " (deleted)"
    ps = [Proc(60, 1, "/", 1, 2, "sh pane", "", 60),
          Proc(61, 60, gone, 1, 3, "pytest", "sh", 60),
          Proc(62, 1, gone, 1, 4, "pytest", "", 60,
               environ="WORKER_SESSION=s1")]
    with store.transaction(tmp_path) as doc:
        doc["procs"] = {p.key: {"cpu": p.cpu, "since": T0.timestamp() - 3600} for p in ps}
    w = _world(T0, ps, panes=[60])
    w.pane_pid = lambda pane: 60
    engine.pulse(plan, tmp_path, Config(), w)
    assert store.read(tmp_path)["leftovers"] == []
    assert engine.reap(plan, tmp_path, Config(), w, False) == []


def test_reap_uses_current_pane_proof_even_with_stale_worker_status(tmp_path):
    plan = _setup(tmp_path)
    p = Proc(61, 60, WT + " (deleted)", 1, 3, "pytest", "sh", 60)
    w = _world(T0, [Proc(60, 1, "/", 1, 2, "sh pane", "", 60), p], panes=[60])
    w.pane_pid = lambda pane: 60
    with store.transaction(tmp_path) as doc:
        doc["workers"]["a"]["worker"] = "dead"
        doc["items"]["a"]["worker"] = "dead"
        doc["procs"] = {p.key: {"cpu": p.cpu, "since": T0.timestamp() - 3600}}
    assert engine.reap(plan, tmp_path, Config(), w, False) == []


def test_report_claims_detached_pid_until_worker_dies(tmp_path):
    plan = _setup(tmp_path)
    p = Proc(80, 1, "/elsewhere", 10, 800, "cargo test", "", 60)
    w = _world(T0, [p], panes=[])
    engine.report(plan, tmp_path, w, "a", "running", "cargo test continues", claim_pids=[80])
    assert store.read(tmp_path)["workers"]["a"]["claimed_pids"] == [p.key]
    engine.pulse(plan, tmp_path, Config(), w)
    assert store.read(tmp_path)["leftovers"] == []
    with store.transaction(tmp_path) as doc:
        doc["workers"]["a"]["worker"] = "retired"
        doc["items"]["a"].update(worker="dead", state="done")
    engine.pulse(plan, tmp_path, Config(), w)
    assert [f["pid"] for f in store.read(tmp_path)["leftovers"]] == [80]


def test_claimed_child_remains_owned_after_parent_exits(tmp_path):
    plan = _setup(tmp_path)
    root = Proc(80, 1, "/elsewhere", 10, 800, "setsid cargo test", "", 60)
    child = Proc(81, 80, "/elsewhere", 10, 801, "test binary", "cargo", 60)
    ps = [root]
    w = _world(T0, [], panes=[])
    w.scan = lambda: ps
    engine.report(plan, tmp_path, w, "a", "running", "test continues", claim_pids=[80])
    ps = [root, child]
    engine.pulse(plan, tmp_path, Config(), w)
    assert child.key in store.read(tmp_path)["workers"]["a"]["claimed_pids"]
    with store.transaction(tmp_path) as doc:
        doc["workers"]["a"]["worker"] = "retired"
        doc["items"]["a"].update(worker="dead", state="done")
    ps = [replace(child, ppid=1)]
    engine.pulse(plan, tmp_path, Config(), w)
    assert [f["pid"] for f in store.read(tmp_path)["leftovers"]] == [81]


def test_claimed_pids_are_pruned_as_children_exit(tmp_path):
    plan = _setup(tmp_path)
    root = Proc(80, 1, "/elsewhere", 10, 800, "server", "", 60)
    child = Proc(81, 80, "/elsewhere", 10, 801, "helper", "server", 60)
    ps = [root]
    w = _world(T0, [], panes=[])
    w.scan = lambda: ps
    engine.report(plan, tmp_path, w, "a", "running", "server", claim_pids=[80])
    ps = [root, child]
    engine.pulse(plan, tmp_path, Config(), w)
    assert store.read(tmp_path)["workers"]["a"]["claimed_pids"] == [root.key, child.key]
    ps = [root]
    engine.pulse(plan, tmp_path, Config(), w)
    assert store.read(tmp_path)["workers"]["a"]["claimed_pids"] == [root.key]
    new_child = replace(child, pid=82, start=802)
    ps = [root, new_child]
    engine.pulse(plan, tmp_path, Config(), w)
    assert store.read(tmp_path)["workers"]["a"]["claimed_pids"] == [root.key, new_child.key]


def test_reap_persists_observed_claimed_children_with_watcher_stopped(tmp_path):
    plan = _setup(tmp_path)
    root = Proc(80, 1, "/elsewhere", 10, 800, "server", "", 60)
    child = Proc(81, 80, "/elsewhere", 10, 801, "helper", "server", 60)
    ps = [root]
    w = _world(T0, [], panes=[])
    w.scan = lambda: ps
    engine.report(plan, tmp_path, w, "a", "running", "server", claim_pids=[80])
    ps = [root, child]
    assert engine.reap(plan, tmp_path, Config(), w, False) == []
    assert child.key in store.read(tmp_path)["workers"]["a"]["claimed_pids"]
    with store.transaction(tmp_path) as doc:
        doc["workers"]["a"]["worker"] = "retired"
        doc["items"]["a"].update(worker="dead", state="done")
    ps = [replace(child, ppid=1)]
    assert any("pid 81" in line for line in engine.reap(plan, tmp_path, Config(), w, False))
    assert store.read(tmp_path)["workers"]["a"]["claimed_pids"] == [child.key]


def test_a_new_report_prunes_claims_for_exited_processes(tmp_path):
    plan = _setup(tmp_path)
    old = Proc(80, 1, "/elsewhere", 10, 800, "server", "", 60)
    new = Proc(82, 1, "/elsewhere", 10, 802, "server", "", 60)
    ps = [old]
    w = _world(T0, [], panes=[])
    w.scan = lambda: ps
    engine.report(plan, tmp_path, w, "a", "running", "old", claim_pids=[80])
    ps = [new]
    engine.report(plan, tmp_path, w, "a", "running", "new", claim_pids=[82])
    assert store.read(tmp_path)["workers"]["a"]["claimed_pids"] == [new.key]


def test_reap_rechecks_stale_live_status_before_exempting_a_claim(tmp_path):
    plan = _setup(tmp_path)
    p = Proc(80, 1, "/elsewhere", 10, 800, "cargo test", "", 60)
    w = _world(T0, [p], panes=[])
    w.coord.live_sessions = lambda repo: set()
    w.pane_has_session = lambda pane, sid: False
    with store.transaction(tmp_path) as doc:
        doc["workers"]["a"].update(worker="live", claimed_pids=[p.key])
        doc["items"]["a"]["worker"] = "live"
    lines = engine.reap(plan, tmp_path, Config(), w, False)
    assert len(lines) == 1 and "pid 80" in lines[0]


def test_reap_rechecks_stale_live_status_for_token_process(tmp_path):
    plan = _setup(tmp_path)
    p = Proc(80, 1, WT + " (deleted)", 10, 800, "sh -c zamu-worker:s1", "", 60)
    w = _world(T0, [p], panes=[])
    w.coord.live_sessions = lambda repo: set()
    w.pane_has_session = lambda pane, sid: False
    with store.transaction(tmp_path) as doc:
        doc["workers"]["a"]["worker"] = "live"
        doc["items"]["a"]["worker"] = "live"
        doc["procs"] = {p.key: {"cpu": p.cpu, "since": T0.timestamp() - 3600}}
    assert any("pid 80" in line for line in engine.reap(plan, tmp_path, Config(), w, False))


def test_reap_rechecks_legacy_item_without_worker_registry(tmp_path):
    plan = _setup(tmp_path)
    p = Proc(80, 1, WT + " (deleted)", 10, 800, "sh -c zamu-worker:s1", "", 60)
    w = _world(T0, [p], panes=[])
    w.coord.live_sessions = lambda repo: set()
    w.pane_has_session = lambda pane, sid: False
    with store.transaction(tmp_path) as doc:
        doc.pop("workers")
        doc["items"]["a"]["worker"] = "live"
        doc["procs"] = {p.key: {"cpu": p.cpu, "since": T0.timestamp() - 3600}}
    assert any("pid 80" in line for line in engine.reap(plan, tmp_path, Config(), w, False))


def test_reap_does_not_act_when_worker_liveness_is_unreadable(tmp_path):
    plan = _setup(tmp_path)
    p = Proc(80, 1, "/elsewhere", 10, 800, "cargo test", "", 60)
    w = _world(T0, [p], panes=[])
    w.pane_has_session = lambda pane, sid: None
    with store.transaction(tmp_path) as doc:
        doc["workers"]["a"].update(worker="live", claimed_pids=[p.key])
        doc["items"]["a"]["worker"] = "live"
    killed = []
    assert engine.reap(plan, tmp_path, Config(), w, True,
                       kill=lambda proc: killed.append(proc.pid) or "killed") == []
    assert killed == []


def test_claim_pid_requires_a_readable_existing_process(tmp_path):
    plan = _setup(tmp_path)
    import pytest
    with pytest.raises(engine.EngineError, match="could not read"):
        engine.report(plan, tmp_path, _world(T0, None), "a", "running", "claim", claim_pids=[80])
    with pytest.raises(engine.EngineError, match="not in the process table"):
        engine.report(plan, tmp_path, _world(T0, []), "a", "running", "claim", claim_pids=[80])


def test_report_cli_accepts_multiple_claimed_pids():
    args = cli.build_parser().parse_args(["report", "--plan", "p", "a", "running", "tests",
                                          "--claim-pid", "80", "--claim-pid", "81"])
    assert args.claim_pids == [80, 81]
