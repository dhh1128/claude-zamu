from __future__ import annotations

import os
import subprocess
import sys
import time

import pytest

from zamu import procs
from zamu.procs import Proc

WT = "/r/.worktrees/a"
TREES = {WT: ("a", "running"), "/r/.worktrees/b": ("b", "done")}


def P(pid, cwd, ppid=500, cpu=10, parent="bash", cmd="pytest"):
    return Proc(pid, ppid, cwd, cpu, 1000 + pid, cmd, parent, 60)


def test_orphans_in_a_worktree_are_found_and_idleness_is_noted():
    ps = [P(1, WT + "/tests", ppid=1, parent=""), P(2, WT, parent="claude"),
          P(3, WT, ppid=42, parent="systemd"), P(4, "/elsewhere", ppid=1)]
    prev = {p.key: {"cpu": p.cpu, "since": 0.0} for p in ps}
    f = {x.proc.pid: x for x in procs.analyse(ps, TREES, prev, now=3600.0, idle_minutes=30)}
    assert set(f) == {1, 3}
    assert f[1].why == ("orphaned", "idle 60m") and f[1].item == "a"
    assert f[3].why == ("orphaned", "idle 60m")
    assert not f[1].reapable  # a live worker may still be waiting on it


def test_a_quiet_process_that_is_not_orphaned_is_not_a_finding():
    """The worker's own claude and shell idle in its worktree whenever it waits."""
    prev = {"2:1002": {"cpu": 10, "since": 0.0}}
    assert procs.analyse([P(2, WT, parent="claude")], TREES, prev, 99999.0, 30) == []


def test_recent_or_active_orphan_and_claude_background_shell_are_ignored():
    old = P(10, WT, ppid=1, cpu=10)
    recent = P(11, WT, ppid=1, cpu=10)
    shell = P(12, WT, ppid=1, cpu=10,
              cmd="bash -c source ~/.claude/shell-snapshots/snapshot-bash-123")
    absolute_shell = P(13, WT, ppid=1, cpu=10,
                       cmd="bash -c source /home/me/.claude/shell-snapshots/snapshot-bash-456")
    prior = {p.key: {"cpu": 10, "since": 0.0} for p in (old, recent, shell, absolute_shell)}
    aged = [procs.Proc(p.pid, p.ppid, p.cwd, p.cpu, p.start, p.cmd, p.parent_cmd,
                       60 if p.pid != 11 else 17) for p in (old, recent, shell, absolute_shell)]
    assert [f.proc.pid for f in procs.analyse(aged, TREES, prior, 3600, 30,
                                              protected=set())] == [10]
    moved = procs.Proc(10, 1, WT, 11, old.start, old.cmd, old.parent_cmd, 60)
    assert procs.analyse([moved], TREES, prior, 3600, 30) == []


def test_deleted_worktrees_are_reapable_even_when_no_plan_owns_them():
    ps = [P(5, "/x/.worktrees/gone (deleted)", ppid=1), P(6, "/tmp/gone (deleted)", ppid=1)]
    prev = {p.key: {"cpu": p.cpu, "since": 0.0} for p in ps}
    (f,) = procs.analyse(ps, TREES, prev, 3600.0, 30, protected=set())
    assert f.proc.pid == 5 and f.item == "" and f.reapable
    (f,) = procs.analyse(ps, TREES, prev, 3600.0, 30)  # panes unknown: nothing is reapable
    assert not f.reapable
    assert f.why == ("its directory was deleted", "idle 60m")


def test_orphans_of_a_finished_item_are_reapable():
    p = P(7, "/r/.worktrees/b", ppid=1)
    (f,) = procs.analyse([p], TREES, {p.key: {"cpu": p.cpu, "since": 0.0}},
                         3600.0, 30, protected=set())
    assert f.item == "b" and f.reapable


def test_live_worker_processes_are_absent_even_in_deleted_worktree():
    gone = WT + " (deleted)"
    ps = [P(70, gone, ppid=1, cmd="sh -c zamu-worker:sid-1"),
          P(71, gone, ppid=70, cmd="pytest"),
          P(72, gone, ppid=1, cmd="helper --session sid-1")]
    prev = {p.key: {"cpu": p.cpu, "since": 0.0} for p in ps}
    assert procs.analyse(ps, TREES, prev, 3600, 30,
                         identities={"sid-1": ("plan", "a", "live"),
                                     "session:sid-1": ("plan", "a", "live")},
                         plan_name="plan") == []


def test_session_identity_skips_regex_for_absent_ids(monkeypatch):
    p = P(73, "/elsewhere", ppid=1, cmd="helper --session xabcx")
    p = procs.Proc(p.pid, p.ppid, p.cwd, p.cpu, p.start, p.cmd, p.parent_cmd,
                   p.age_minutes, environ="LONG=" + "q" * 10000)
    identities = {f"session:sid-{n}": ("plan", "a", "live") for n in range(100)}
    identities["session:abc"] = ("plan", "a", "live")
    searched = []
    original = procs.re.search

    def counted(pattern, text):
        searched.append(pattern)
        return original(pattern, text)

    monkeypatch.setattr(procs.re, "search", counted)
    assert procs.analyse([p], {}, {}, 3600, 30, identities=identities,
                         plan_name="plan") == []
    assert searched == [r"(?<![\w-])abc(?![\w-])"]


def test_pane_descendant_is_owned_despite_a_different_cwd():
    ps = [P(70, "/", ppid=1, cmd="pane shell"),
          P(71, WT + " (deleted)", ppid=70, cmd="pytest")]
    prev = {p.key: {"cpu": p.cpu, "since": 0.0} for p in ps}
    assert procs.analyse(ps, TREES, prev, 3600, 30,
                         pane_owners={70: ("plan", "a", "live")},
                         plan_name="plan") == []


def test_session_id_in_environment_owns_process():
    p = procs.Proc(71, 1, WT + " (deleted)", 10, 1071, "pytest", "", 60,
                   environ="WORKER_SESSION=sid-1")
    assert procs.analyse([p], TREES, {p.key: {"cpu": p.cpu, "since": 0.0}},
                         3600, 30, identities={"session:sid-1": ("plan", "a", "live")},
                         plan_name="plan") == []


def test_claimed_detached_process_returns_when_worker_dies_and_pid_reuse_does_not_match():
    p = P(80, "/elsewhere", ppid=1)
    previous = {p.key: {"cpu": p.cpu, "since": 0.0}}
    claim = {p.key: ("plan", "a", "live")}
    assert procs.analyse([p], TREES, previous, 3600, 30, claims=claim,
                         plan_name="plan") == []
    claim[p.key] = ("plan", "a", "dead")
    found = procs.analyse([p], TREES, previous, 3600, 30, claims=claim,
                          plan_name="plan")
    assert [f.proc.pid for f in found] == [80]
    reused = procs.Proc(80, 1, "/elsewhere", 10, p.start + 1, "pytest", "", 60)
    assert procs.analyse([reused], TREES, previous, 3600, 30, claims=claim,
                         plan_name="plan") == []


def test_current_worker_identity_overrides_an_old_pid_claim():
    p = P(80, WT + " (deleted)", ppid=1, cmd="sh -c zamu-worker:new-worker")
    old_claim = {p.key: ("plan", "a", "retired")}
    assert procs.analyse([p], TREES, {}, 3600, 30, claims=old_claim,
                         identities={"new-worker": ("plan", "b", "live")},
                         plan_name="plan") == []


def test_unknown_worker_or_unreadable_environment_cannot_prove_a_leftover():
    p = procs.Proc(90, 1, WT + " (deleted)", 10, 1090,
                   "helper --session-id sid-1", "", 60)
    previous = {p.key: {"cpu": p.cpu, "since": 0.0}}
    assert procs.analyse([p], TREES, previous, 3600, 30,
                         identities={"session:sid-1": ("plan", "a", "unknown")},
                         plan_name="plan") == []
    unreadable = procs.Proc(91, 1, WT + " (deleted)", 10, 1091, "helper", "", 60,
                            environ=None)
    previous[unreadable.key] = {"cpu": unreadable.cpu, "since": 0.0}
    assert procs.analyse([unreadable], TREES, previous, 3600, 30,
                         plan_name="plan") == []


def test_unreadable_root_ancestor_does_not_hide_an_orphan():
    root = procs.Proc(1, 0, "/", 0, 1, "systemd", "", 60, environ=None)
    orphan = P(90, WT, ppid=1, parent="systemd")
    previous = {orphan.key: {"cpu": orphan.cpu, "since": 0.0}}
    found = procs.analyse([root, orphan], TREES, previous, 3600, 30,
                          plan_name="plan")
    assert [f.proc.pid for f in found] == [90]


def test_claim_covers_descendants_outside_trees_and_records_their_cpu():
    ps = [P(80, "/elsewhere", ppid=1), P(81, "/elsewhere", ppid=80),
          P(82, "/elsewhere", ppid=81)]
    claims = {ps[0].key: ("plan", "a", "dead")}
    previous = {p.key: {"cpu": p.cpu, "since": 0.0} for p in ps}
    found = procs.analyse(ps, TREES, previous, 3600, 30,
                          claims=claims, plan_name="plan")
    assert {f.proc.pid for f in found} == {80, 81, 82}
    assert set(procs.next_cpu_record(ps, {}, 3600, TREES, claims=claims)) == {
        p.key for p in ps}


def test_cpu_record_carries_since_forward_only_while_cpu_is_still():
    ps = [P(1, WT, cpu=10)]
    r1 = procs.next_cpu_record(ps, {}, 100.0, TREES)
    assert r1 == {"1:1001": {"cpu": 10, "since": 100.0}}
    assert procs.next_cpu_record(ps, r1, 200.0, TREES)["1:1001"]["since"] == 100.0
    moved = [P(1, WT, cpu=11)]
    assert procs.next_cpu_record(moved, r1, 200.0, TREES)["1:1001"]["since"] == 200.0
    assert procs.next_cpu_record([P(9, "/elsewhere")], {}, 1.0, TREES) == {}


@pytest.mark.skipif(not os.path.isdir("/proc"), reason="Linux /proc")
def test_scan_sees_a_real_orphan_and_its_deleted_directory(tmp_path):
    wt = tmp_path / ".worktrees" / "t"
    wt.mkdir(parents=True)
    # The shell starts sleep in the background and exits, so sleep is reparented.
    subprocess.run(["sh", "-c", "sleep 60 >/dev/null 2>&1 &"], cwd=wt, check=True)
    time.sleep(0.3)
    mine = [p for p in procs.scan() if p.path == str(wt) and p.cmd.startswith("sleep")]
    assert len(mine) == 1 and mine[0].orphan
    os.rmdir(wt)
    (p,) = [p for p in procs.scan() if p.pid == mine[0].pid]
    assert p.deleted and p.path == str(wt)
    (f,) = procs.analyse([p], {}, {p.key: {"cpu": p.cpu, "since": 0.0}},
                         1.0, 0, protected=set())
    assert f.reapable
    assert procs.kill(p, grace=2.0) in (f"{p.pid} terminated", f"{p.pid} killed")
    assert p.pid not in {q.pid for q in procs.scan()}
