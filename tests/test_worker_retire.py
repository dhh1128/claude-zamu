"""Finished workers stay registered until their proof dies or the PM retires them."""

from __future__ import annotations

import datetime as dt
import os
from pathlib import Path

import pytest

from fakes import git, make_repo
from zamu import cli, engine, render, store
from zamu.config import Config
from zamu.plan import parse

NOW = dt.datetime(2026, 10, 13, tzinfo=dt.timezone.utc)


def fake_empty_display(tmp_path: Path, monkeypatch, panes: str = "", fail_list: bool = False):
    """tmux 3.6 can exit successfully with empty display output for a missing pane."""
    bindir = tmp_path / "fakebin"
    bindir.mkdir()
    tmux = bindir / "tmux"
    tmux.write_text("""#!/usr/bin/env python3
import os, sys
if sys.argv[1] == "list-panes":
    if os.environ.get("FAKE_TMUX_FAIL_LIST"):
        print("no server running", file=sys.stderr)
        sys.exit(1)
    print(os.environ.get("FAKE_TMUX_PANES", ""), end="")
elif sys.argv[1] == "display-message":
    print("")
else:
    sys.exit(2)
""")
    tmux.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("FAKE_TMUX_PANES", panes)
    if fail_list:
        monkeypatch.setenv("FAKE_TMUX_FAIL_LIST", "1")


def test_empty_display_for_missing_pane_proves_it_gone(tmp_path, monkeypatch):
    fake_empty_display(tmp_path, monkeypatch, panes="%8\n%10\n")
    assert cli._pane_has_session("%9", "") is False
    assert cli._pane_has_session("%9", "worker-token") is False
    assert cli._pane_has_session("%8", "") is None
    assert cli._pane_exists("%8") is True
    assert cli._pane_has_session("%8", "worker-token") is None


def test_failed_list_panes_leaves_liveness_unknown(tmp_path, monkeypatch):
    fake_empty_display(tmp_path, monkeypatch, fail_list=True)
    assert cli._pane_exists("%9") is None
    assert cli._pane_has_session("%9", "") is None
    assert cli._pane_has_session("%9", "worker-token") is None


def test_worker_plan_option_works_before_or_after_action():
    parser = cli.build_parser()
    before = parser.parse_args(["worker", "--plan", "example", "retire", "wid"])
    after = parser.parse_args(["worker", "retire", "wid", "--plan", "example"])
    assert before.plan == after.plan == "example"


def test_gone_pane_is_dead_and_can_be_retired_without_kill(tmp_path, monkeypatch):
    plan, repo, tree = setup_worker(tmp_path)
    fake_empty_display(tmp_path, monkeypatch, panes="%8\n")
    world = engine.World(scan=lambda: [], now=lambda: NOW, pane_exists=cli._pane_exists,
                         pane_has_session=cli._pane_has_session)
    engine.refresh_idle_workers(plan, tmp_path, world)
    assert store.read(tmp_path)["workers"]["cx"]["worker"] == "dead"
    assert "cx (codex)" not in render.summary(plan, store.read(tmp_path), Config(), NOW)["idle_workers"]
    calls = []

    def run(argv):
        calls.append(list(argv))
        return engine.launch_mod.default_run(argv)

    retire_world = engine.World(scan=lambda: [], now=lambda: NOW, run=run, pane_exists=cli._pane_exists,
                                pane_has_session=cli._pane_has_session)
    assert "retired" in engine.worker_retire(plan, tmp_path, retire_world, "cx")
    assert not tree.exists()
    assert git("-C", str(repo), "branch", "--list", "a").strip() == "a"
    assert not any(c[0] == "tmux" for c in calls)
    assert store.read(tmp_path)["workers"]["cx"]["worker"] == "retired"


def test_present_hand_started_pane_is_live_but_cannot_be_killed(tmp_path, monkeypatch):
    plan, _, tree = setup_worker(tmp_path)
    fake_empty_display(tmp_path, monkeypatch, panes="%9\n")
    def run(argv):
        if argv[0] == "tmux":
            pytest.fail("retirement attempted to kill an unowned pane")
        return engine.launch_mod.default_run(argv)

    world = engine.World(scan=lambda: [], now=lambda: NOW, run=run, pane_exists=cli._pane_exists,
                         pane_has_session=cli._pane_has_session)
    engine.refresh_idle_workers(plan, tmp_path, world)
    assert store.read(tmp_path)["workers"]["cx"]["worker"] == "live"
    with pytest.raises(engine.EngineError, match="cannot prove"):
        engine.worker_retire(plan, tmp_path, world, "cx")
    assert tree.exists()
    assert store.read(tmp_path)["workers"]["cx"]["worker"] != "retired"


def setup_worker(tmp_path: Path):
    repo = make_repo(tmp_path, "app")
    plan = parse(f'[items.a]\ntitle="A"\nkind="build"\nrepo="{repo}"\noracle="manual"\n'
                 f'[items.b]\ntitle="B"\nkind="build"\nrepo="{repo}"\noracle="manual"\n',
                 tmp_path / "plan.toml")
    tree = repo / ".worktrees" / "a"
    tree.parent.mkdir()
    git("-C", str(repo), "worktree", "add", "-q", "-b", "a", str(tree))
    (tree / ".zamu").mkdir()
    (tree / ".zamu" / ".gitignore").write_text("*\n")
    world = engine.World(scan=lambda: [], now=lambda: NOW, pane_exists=lambda pane: True)
    engine.worker_add(tmp_path, world, "cx", "codex", pane="%9", worktree=str(tree))
    engine.assign(plan, tmp_path, world, "a", "cx")
    engine.mark(plan, tmp_path, world, "a", "done", "merged")
    return plan, repo, tree


def test_finished_worker_with_dead_pane_is_not_assignable(tmp_path):
    plan, _, _ = setup_worker(tmp_path)
    dead = engine.World(scan=lambda: [], now=lambda: NOW + dt.timedelta(hours=1), pane_exists=lambda pane: False)
    engine.pulse(plan, tmp_path, Config(), dead)
    doc = store.read(tmp_path)
    assert doc["workers"]["cx"]["worker"] == "dead"
    assert render.summary(plan, doc, Config(), NOW)["idle_workers"] == []
    with pytest.raises(engine.EngineError, match="dead"):
        engine.assign(plan, tmp_path, dead, "b", "cx")


def test_assign_checks_proof_even_before_another_pulse(tmp_path):
    plan, _, _ = setup_worker(tmp_path)
    dead = engine.World(scan=lambda: [], now=lambda: NOW, pane_exists=lambda pane: False)
    with pytest.raises(engine.EngineError, match="dead"):
        engine.assign(plan, tmp_path, dead, "b", "cx")


def test_unreadable_proof_does_not_restore_a_dead_worker(tmp_path):
    plan, _, _ = setup_worker(tmp_path)
    dead = engine.World(scan=lambda: [], now=lambda: NOW, pane_exists=lambda pane: False)
    engine.refresh_idle_workers(plan, tmp_path, dead)
    unknown = engine.World(scan=lambda: [], now=lambda: NOW, pane_exists=lambda pane: None)
    engine.refresh_idle_workers(plan, tmp_path, unknown)
    doc = store.read(tmp_path)
    assert doc["workers"]["cx"]["worker"] == "dead"
    assert render.summary(plan, doc, Config(), NOW)["idle_workers"] == []


def test_unreadable_proof_removes_a_live_worker_from_assignable_list(tmp_path):
    plan, _, _ = setup_worker(tmp_path)
    live = engine.World(scan=lambda: [], now=lambda: NOW, pane_exists=lambda pane: True)
    engine.refresh_idle_workers(plan, tmp_path, live)
    assert render.summary(plan, store.read(tmp_path), Config(), NOW)["idle_workers"] == ["cx (codex)"]
    unknown = engine.World(scan=lambda: [], now=lambda: NOW, pane_exists=lambda pane: None)
    engine.refresh_idle_workers(plan, tmp_path, unknown)
    doc = store.read(tmp_path)
    assert doc["workers"]["cx"]["worker"] == "unknown"
    assert render.summary(plan, doc, Config(), NOW)["idle_workers"] == []
    assert "idle workers, unknown: cx (codex)" in render.board(plan, doc, Config(), NOW)
    with pytest.raises(engine.EngineError, match="unknown"):
        engine.assign(plan, tmp_path, unknown, "b", "cx")


def test_launched_workers_token_must_remain_in_its_pane(tmp_path):
    plan, _, _ = setup_worker(tmp_path)
    with store.transaction(tmp_path) as doc:
        doc["workers"]["cx"].update({"ours": True, "token": "launch-id"})
    seen = []
    world = engine.World(scan=lambda: [], now=lambda: NOW,
                         pane_has_session=lambda pane, token: seen.append(token) or False)
    engine.refresh_idle_workers(plan, tmp_path, world)
    assert seen == ["launch-id"]
    assert store.read(tmp_path)["workers"]["cx"]["worker"] == "dead"


def test_retire_closes_window_removes_clean_tree_and_keeps_branch(tmp_path):
    plan, repo, tree = setup_worker(tmp_path)
    with store.transaction(tmp_path) as doc:
        doc["workers"]["cx"].update({"ours": True, "token": "launch-id"})
    calls = []
    proofs = []

    def run(argv):
        calls.append(list(argv))
        if argv[0] == "tmux":
            return 0, "", ""
        return engine.launch_mod.default_run(argv)

    world = engine.World(scan=lambda: [], now=lambda: NOW, run=run,
                         pane_has_session=lambda pane, token: proofs.append((pane, token)) or True)
    assert "retired" in engine.worker_retire(plan, tmp_path, world, "cx")
    assert not tree.exists()
    assert git("-C", str(repo), "branch", "--list", "a").strip() == "a"
    assert ["tmux", "kill-window", "-t", "%9"] in calls
    assert proofs == [("%9", "launch-id")]
    assert store.read(tmp_path)["workers"]["cx"]["worker"] == "retired"
    assert any(e["what"] == "worker-retire" for e in store.events(tmp_path))
    with pytest.raises(engine.EngineError, match="retired"):
        engine.assign(plan, tmp_path, world, "b", "cx")


def test_retire_refuses_to_kill_a_reused_pane(tmp_path):
    plan, _, tree = setup_worker(tmp_path)
    with store.transaction(tmp_path) as doc:
        doc["workers"]["cx"].update({"ours": True, "token": "launch-id"})
    calls = []

    def run(argv):
        calls.append(list(argv))
        return engine.launch_mod.default_run(argv)

    def pane_has_session(pane, token):
        return token == ""  # pane exists, but another process replaced our worker token

    world = engine.World(scan=lambda: [], now=lambda: NOW, run=run, pane_exists=lambda pane: True,
                         pane_has_session=pane_has_session)
    with pytest.raises(engine.EngineError, match="cannot prove"):
        engine.worker_retire(plan, tmp_path, world, "cx")
    assert tree.exists()
    assert not any(c[0] == "tmux" for c in calls)


def test_retire_refuses_a_live_hand_started_pane_without_identity(tmp_path):
    plan, _, tree = setup_worker(tmp_path)
    world = engine.World(scan=lambda: [], now=lambda: NOW, pane_exists=lambda pane: True)
    with pytest.raises(engine.EngineError, match="cannot prove"):
        engine.worker_retire(plan, tmp_path, world, "cx")
    assert tree.exists()


def test_retire_can_close_a_pane_with_its_recorded_session_id(tmp_path):
    plan, _, tree = setup_worker(tmp_path)
    with store.transaction(tmp_path) as doc:
        doc["workers"]["cx"]["session"] = "sid-1"
    calls = []

    def run(argv):
        calls.append(list(argv))
        return (0, "", "") if argv[0] == "tmux" else engine.launch_mod.default_run(argv)

    world = engine.World(scan=lambda: [], now=lambda: NOW, run=run,
                         pane_has_session=lambda pane, identity: identity == "sid-1")
    engine.worker_retire(plan, tmp_path, world, "cx")
    assert not tree.exists()
    assert ["tmux", "kill-window", "-t", "%9"] in calls


def test_retire_skips_kill_when_the_recorded_pane_is_gone(tmp_path):
    plan, _, tree = setup_worker(tmp_path)
    calls = []

    def run(argv):
        calls.append(list(argv))
        return engine.launch_mod.default_run(argv)

    world = engine.World(scan=lambda: [], now=lambda: NOW, run=run, pane_exists=lambda pane: False,
                         pane_has_session=lambda pane, identity: False)
    engine.worker_retire(plan, tmp_path, world, "cx")
    assert not tree.exists()
    assert not any(c[0] == "tmux" for c in calls)


def test_retire_refuses_dirty_tree_without_killing_window(tmp_path):
    plan, _, tree = setup_worker(tmp_path)
    (tree / "unsaved.txt").write_text("keep me")
    calls = []

    def run(argv):
        calls.append(list(argv))
        return engine.launch_mod.default_run(argv)

    with pytest.raises(engine.EngineError, match="dirty"):
        engine.worker_retire(plan, tmp_path, engine.World(scan=lambda: [], now=lambda: NOW, run=run), "cx")
    assert tree.exists()
    assert not any(c[0] == "tmux" for c in calls)
    assert store.read(tmp_path)["workers"]["cx"].get("worker") != "retired"


def test_retire_refuses_active_worker(tmp_path):
    plan, _, _ = setup_worker(tmp_path)
    world = engine.World(scan=lambda: [], now=lambda: NOW, pane_exists=lambda pane: True)
    engine.assign(plan, tmp_path, world, "b", "cx")
    with pytest.raises(engine.EngineError, match="active"):
        engine.worker_retire(plan, tmp_path, world, "cx")


def test_retire_never_removes_the_main_checkout(tmp_path):
    plan, repo, _ = setup_worker(tmp_path)
    with store.transaction(tmp_path) as doc:
        doc["workers"]["cx"]["worktree"] = str(repo)
    calls = []

    def run(argv):
        calls.append(list(argv))
        return engine.launch_mod.default_run(argv)

    with pytest.raises(engine.EngineError, match="main checkout"):
        engine.worker_retire(plan, tmp_path, engine.World(scan=lambda: [], now=lambda: NOW, run=run), "cx")
    assert repo.exists()
    assert not any(c[0] == "tmux" for c in calls)


# ---- 2026-11-05: retire deleted a live session's worktree and its ignored files ----------
#
# The PM of plan pr1685-attribs registered itself, by session id and with no pane, as the
# worker for its own item, in a worktree it had entered. After the item landed it ran
# `zamu worker retire`, which removed the tree from under the live session: nothing asked
# whether the recorded session still ran, and "clean" did not count gitignored files, so a
# keri-review-panel synthesis and its reports in `.ignored/` went with it.

from zamu.coord import Coord
from zamu import procs as procs_mod


class BoardCoord(Coord):
    def __init__(self, live):
        self.live = live

    def live_sessions(self, repo):
        return self.live


def paneless_session_worker(tmp_path, live):
    plan, repo, tree = setup_worker(tmp_path)
    with store.transaction(tmp_path) as doc:
        doc["workers"]["cx"].update({"pane": "", "session": "sid-pm", "engine": "claude"})
    return plan, repo, tree, engine.World(scan=lambda: [], now=lambda: NOW, coord=BoardCoord(live))


def test_retire_refuses_while_the_recorded_session_is_live(tmp_path):
    plan, _, tree, world = paneless_session_worker(tmp_path, {"sid-pm"})
    with pytest.raises(engine.EngineError, match="still running"):
        engine.worker_retire(plan, tmp_path, world, "cx")
    assert tree.exists()
    assert store.read(tmp_path)["workers"]["cx"].get("worker") != "retired"


def test_retire_refuses_when_session_liveness_cannot_be_read(tmp_path):
    plan, _, tree, world = paneless_session_worker(tmp_path, None)
    with pytest.raises(engine.EngineError, match="cannot tell"):
        engine.worker_retire(plan, tmp_path, world, "cx")
    assert tree.exists()


def test_retire_removes_the_tree_once_the_session_has_ended(tmp_path):
    plan, _, tree, world = paneless_session_worker(tmp_path, set())
    engine.worker_retire(plan, tmp_path, world, "cx")
    assert not tree.exists()


def test_retire_refuses_while_a_process_works_inside_the_tree(tmp_path):
    plan, _, tree, _ = paneless_session_worker(tmp_path, set())
    shell = procs_mod.Proc(pid=4242, ppid=1, cwd=str(tree / "src"), cpu=0, start=1, cmd="bash")
    world = engine.World(now=lambda: NOW, coord=BoardCoord(set()), scan=lambda: [shell])
    with pytest.raises(engine.EngineError, match="4242"):
        engine.worker_retire(plan, tmp_path, world, "cx")
    assert tree.exists()


def test_retire_ignores_an_ssh_controlmaster_mux_in_the_tree(tmp_path):
    plan, _, tree, _ = paneless_session_worker(tmp_path, set())
    mux = procs_mod.Proc(pid=4242, ppid=1, cwd=str(tree), cpu=0, start=1,
                         cmd="ssh: /home/daniel/.ssh/ctl [mux]")
    world = engine.World(now=lambda: NOW, coord=BoardCoord(set()), scan=lambda: [mux])
    engine.worker_retire(plan, tmp_path, world, "cx")
    assert not tree.exists()


def test_retire_refuses_a_tree_holding_ignored_work(tmp_path):
    plan, repo, tree = setup_worker(tmp_path)
    (repo / ".gitignore").write_text(".ignored/\n__pycache__/\n")
    git("-C", str(repo), "add", ".gitignore")
    git("-C", str(repo), "commit", "-q", "-m", "ignore")
    git("-C", str(tree), "merge", "-q", "--ff-only", "main")
    (tree / ".ignored").mkdir()
    (tree / ".ignored" / "review-synthesis.md").write_text("ten dollars of review")
    with pytest.raises(engine.EngineError, match="review-synthesis.md"):
        engine.worker_retire(plan, tmp_path, engine.World(scan=lambda: [], now=lambda: NOW,
                                                          pane_exists=lambda p: False), "cx")
    assert (tree / ".ignored" / "review-synthesis.md").exists()


def test_retire_still_removes_regenerable_caches(tmp_path):
    plan, repo, tree = setup_worker(tmp_path)
    (repo / ".gitignore").write_text("__pycache__/\n")
    git("-C", str(repo), "add", ".gitignore")
    git("-C", str(repo), "commit", "-q", "-m", "ignore")
    git("-C", str(tree), "merge", "-q", "--ff-only", "main")
    (tree / "pkg" / "__pycache__").mkdir(parents=True)
    (tree / "pkg" / "__pycache__" / "m.cpython-312.pyc").write_bytes(b"\0")
    engine.worker_retire(plan, tmp_path, engine.World(scan=lambda: [], now=lambda: NOW,
                                                      pane_exists=lambda p: False), "cx")
    assert not tree.exists()


def test_retire_removes_ignored_directory_with_valid_cachedir_tag(tmp_path):
    plan, repo, tree = setup_worker(tmp_path)
    (repo / ".gitignore").write_text("target/\n")
    git("-C", str(repo), "add", ".gitignore")
    git("-C", str(repo), "commit", "-q", "-m", "ignore")
    git("-C", str(tree), "merge", "-q", "--ff-only", "main")
    target = tree / "target"
    target.mkdir()
    (target / "CACHEDIR.TAG").write_text("Signature: 8a477f597d28d172789f06886806bc55\n")
    (target / "debug").mkdir()
    (target / "debug" / "cargo.lock").write_text("regenerable")
    porcelain = git("-C", str(tree), "status", "--porcelain", "--ignored", "--untracked-files=all")
    assert "!! target/CACHEDIR.TAG" in porcelain.splitlines()
    assert "!! target/debug/cargo.lock" in porcelain.splitlines()
    engine.worker_retire(plan, tmp_path, engine.World(scan=lambda: [], now=lambda: NOW,
                                                      pane_exists=lambda p: False), "cx")
    assert not tree.exists()


def test_retire_refuses_ignored_directory_with_invalid_cachedir_tag(tmp_path):
    plan, repo, tree = setup_worker(tmp_path)
    (repo / ".gitignore").write_text("target/\n")
    git("-C", str(repo), "add", ".gitignore")
    git("-C", str(repo), "commit", "-q", "-m", "ignore")
    git("-C", str(tree), "merge", "-q", "--ff-only", "main")
    target = tree / "target"
    target.mkdir()
    (target / "CACHEDIR.TAG").write_text("Signature: 8a477f597d28d172789f06886806bc55-not-valid\n")
    (target / "review.md").write_text("keep")
    porcelain = git("-C", str(tree), "status", "--porcelain", "--ignored", "--untracked-files=all")
    assert "!! target/review.md" in porcelain.splitlines()
    with pytest.raises(engine.EngineError, match="review.md"):
        engine.worker_retire(plan, tmp_path, engine.World(scan=lambda: [], now=lambda: NOW,
                                                          pane_exists=lambda p: False), "cx")
    assert tree.exists()


def test_retire_refuses_fifo_cachedir_tag_without_opening_it(tmp_path, monkeypatch):
    plan, repo, tree = setup_worker(tmp_path)
    (repo / ".gitignore").write_text("target/\n")
    git("-C", str(repo), "add", ".gitignore")
    git("-C", str(repo), "commit", "-q", "-m", "ignore")
    git("-C", str(tree), "merge", "-q", "--ff-only", "main")
    target = tree / "target"
    target.mkdir()
    tag = target / "CACHEDIR.TAG"
    os.mkfifo(tag)
    (target / "review.md").write_text("keep")
    original_open = Path.open

    def open_without_fifo(path, *args, **kwargs):
        if path == tag:
            pytest.fail("retire attempted to open a FIFO cache tag")
        return original_open(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", open_without_fifo)
    with pytest.raises(engine.EngineError, match="target/"):
        engine.worker_retire(plan, tmp_path, engine.World(scan=lambda: [], now=lambda: NOW,
                                                          pane_exists=lambda p: False), "cx")
    assert tree.exists()


def test_cachedir_tag_in_ancestor_allows_nested_ignored_files(tmp_path):
    plan, repo, tree = setup_worker(tmp_path)
    (repo / ".gitignore").write_text("target/\n")
    git("-C", str(repo), "add", ".gitignore")
    git("-C", str(repo), "commit", "-q", "-m", "ignore")
    git("-C", str(tree), "merge", "-q", "--ff-only", "main")
    target = tree / "target"
    (target / "debug" / "build").mkdir(parents=True)
    (target / "CACHEDIR.TAG").write_text("Signature: 8a477f597d28d172789f06886806bc55\n")
    (target / "debug" / "build" / "object.o").write_bytes(b"\0")
    porcelain = git("-C", str(tree), "status", "--porcelain", "--ignored", "--untracked-files=all")
    assert "!! target/debug/build/object.o" in porcelain.splitlines()
    engine.worker_retire(plan, tmp_path, engine.World(scan=lambda: [], now=lambda: NOW,
                                                      pane_exists=lambda p: False), "cx")
    assert not tree.exists()


def test_retire_waits_briefly_for_signalled_pane_processes_to_exit(tmp_path):
    plan, _, tree = setup_worker(tmp_path)
    with store.transaction(tmp_path) as doc:
        doc["workers"]["cx"].update({"ours": True, "token": "launch-id"})
    root = procs_mod.Proc(pid=400, ppid=1, cwd=str(tree), cpu=0, start=1, cmd="bash")
    elapsed = [0.0]
    scans = iter([[root], [root], [root], [], []])

    def sleep(seconds):
        with store.transaction(tmp_path, wait=0) as doc:
            doc["concurrent_probe"] = True
        elapsed[0] += seconds

    world = engine.World(now=lambda: NOW,
                         run=lambda a: (0, "", "") if a[0] == "tmux" else engine.launch_mod.default_run(a),
                         pane_has_session=lambda p, t: True, pane_pid=lambda p: 400,
                         scan=lambda: next(scans), monotonic=lambda: elapsed[0],
                         sleep=sleep)
    engine.worker_retire(plan, tmp_path, world, "cx")
    assert elapsed[0] > 0
    assert store.read(tmp_path)["concurrent_probe"] is True
    assert not tree.exists()


def test_retire_rechecks_worker_state_after_releasing_lock_for_exit_wait(tmp_path):
    plan, _, tree = setup_worker(tmp_path)
    with store.transaction(tmp_path) as doc:
        doc["workers"]["cx"].update({"ours": True, "token": "launch-id"})
    root = procs_mod.Proc(pid=400, ppid=1, cwd=str(tree), cpu=0, start=1, cmd="bash")
    elapsed = [0.0]
    scans = iter([[root], [root], []])

    def sleep(seconds):
        with store.transaction(tmp_path, wait=0) as doc:
            doc["workers"]["cx"]["items"].append("b")
            doc["items"]["b"] = {"state": "running", "wid": "cx"}
        elapsed[0] += seconds

    world = engine.World(now=lambda: NOW,
                         run=lambda a: (0, "", "") if a[0] == "tmux" else engine.launch_mod.default_run(a),
                         pane_has_session=lambda p, t: True, pane_pid=lambda p: 400,
                         scan=lambda: next(scans), monotonic=lambda: elapsed[0], sleep=sleep)
    with pytest.raises(engine.EngineError, match="active item"):
        engine.worker_retire(plan, tmp_path, world, "cx")
    assert tree.exists()
    assert store.read(tmp_path)["workers"]["cx"].get("worker") != "retired"


def test_retire_keeps_worktree_with_ignored_work_and_live_peer(tmp_path):
    plan, repo, tree = setup_worker(tmp_path)
    engine.worker_add(tmp_path, engine.World(now=lambda: NOW), "peer", "subagent", worktree=str(tree))
    engine.assign(plan, tmp_path, engine.World(now=lambda: NOW), "b", "peer")
    (tree / "notes.md").write_text("peer is editing")
    peer = procs_mod.Proc(pid=4242, ppid=1, cwd=str(tree), cpu=0, start=1, cmd="peer")
    calls = []
    world = engine.World(now=lambda: NOW, scan=lambda: [peer], pane_exists=lambda p: False,
                         run=lambda a: calls.append(list(a)) or engine.launch_mod.default_run(a))
    result = engine.worker_retire(plan, tmp_path, world, "cx", keep_worktree=True)
    assert "worktree kept" in result
    assert tree.exists() and (tree / "notes.md").read_text() == "peer is editing"
    assert not any(c[:2] == ["git", "-C"] and "remove" in c for c in calls)
    assert store.read(tmp_path)["workers"]["cx"]["worker"] == "retired"
    assert store.read(tmp_path)["items"]["b"]["state"] == "running"
    assert git("-C", str(repo), "branch", "--list", "a").strip() == "+ a"


def test_retire_keep_worktree_still_closes_a_proven_pane(tmp_path):
    plan, _, tree = setup_worker(tmp_path)
    (tree / "peer-draft.md").write_text("in progress")
    with store.transaction(tmp_path) as doc:
        doc["workers"]["cx"].update({"ours": True, "token": "launch-id"})
    calls = []
    world = engine.World(now=lambda: NOW,
                         run=lambda a: calls.append(list(a)) or ((0, "", "") if a[0] == "tmux" else engine.launch_mod.default_run(a)),
                         pane_has_session=lambda pane, token: token == "launch-id",
                         scan=lambda: pytest.fail("keeping a worktree must not inspect its processes"))
    result = engine.worker_retire(plan, tmp_path, world, "cx", keep_worktree=True)
    assert ["tmux", "kill-window", "-t", "%9"] in calls
    assert (tree / "peer-draft.md").read_text() == "in progress"
    assert "window closed" in result and "worktree kept" in result
    assert store.read(tmp_path)["workers"]["cx"]["worker"] == "retired"


def test_closing_a_proven_pane_does_not_excuse_another_process_in_the_tree(tmp_path):
    # Hostile p1.1: the pane's own processes die with its window; a stranger's do not.
    plan, _, tree = setup_worker(tmp_path)
    with store.transaction(tmp_path) as doc:
        doc["workers"]["cx"].update({"ours": True, "token": "launch-id"})
    mine = procs_mod.Proc(pid=500, ppid=400, cwd=str(tree), cpu=0, start=1, cmd="bash")
    other = procs_mod.Proc(pid=4242, ppid=1, cwd=str(tree), cpu=0, start=1, cmd="pytest")
    calls = []
    world = engine.World(now=lambda: NOW, run=lambda a: calls.append(list(a)) or ((0, "", "") if a[0] == "tmux" else engine.launch_mod.default_run(a)),
                         pane_has_session=lambda p, t: True, pane_pid=lambda p: 400,
                         scan=lambda: [mine, other])
    with pytest.raises(engine.EngineError, match="4242"):
        engine.worker_retire(plan, tmp_path, world, "cx")
    assert not any(c[0] == "tmux" for c in calls)


def test_the_proven_panes_own_processes_do_not_block_retirement(tmp_path):
    plan, _, tree = setup_worker(tmp_path)
    with store.transaction(tmp_path) as doc:
        doc["workers"]["cx"].update({"ours": True, "token": "launch-id"})
    root = procs_mod.Proc(pid=400, ppid=1, cwd=str(tree), cpu=0, start=1, cmd="bash")
    kid = procs_mod.Proc(pid=500, ppid=400, cwd=str(tree), cpu=0, start=1, cmd="claude")

    def run(argv):
        return (0, "", "") if argv[0] == "tmux" else engine.launch_mod.default_run(argv)

    world = engine.World(now=lambda: NOW, run=run, pane_has_session=lambda p, t: True,
                         pane_pid=lambda p: 400, scan=lambda: next(scans))
    scans = iter([[root, kid], [], []])  # the window's processes end when it closes
    engine.worker_retire(plan, tmp_path, world, "cx")
    assert not tree.exists()


def test_an_unreadable_process_table_does_not_prove_the_tree_empty(tmp_path):
    # Hostile p1.2.
    plan, _, tree, _ = paneless_session_worker(tmp_path, set())
    world = engine.World(now=lambda: NOW, coord=BoardCoord(set()), scan=lambda: None)
    with pytest.raises(engine.EngineError, match="process table"):
        engine.worker_retire(plan, tmp_path, world, "cx")
    assert tree.exists()


def test_a_hand_placed_file_in_a_venv_is_not_a_cache(tmp_path):
    # Hostile p1.3: a cache directory's name does not make every file in it regenerable.
    plan, repo, tree = setup_worker(tmp_path)
    (repo / ".gitignore").write_text("venv/\n")
    git("-C", str(repo), "add", ".gitignore")
    git("-C", str(repo), "commit", "-q", "-m", "ignore")
    git("-C", str(tree), "merge", "-q", "--ff-only", "main")
    (tree / "venv" / "lib").mkdir(parents=True)
    (tree / "venv" / "lib" / "site.py").write_text("")
    (tree / "venv" / "irreplaceable-review.md").write_text("keep")
    with pytest.raises(engine.EngineError, match="irreplaceable-review.md"):
        engine.worker_retire(plan, tmp_path, engine.World(now=lambda: NOW, scan=lambda: [],
                                                          pane_exists=lambda p: False), "cx")


def test_a_pane_child_that_outlives_the_window_keeps_the_tree(tmp_path):
    # Hostile p2.2: a `nohup` child of the pane survives kill-window; check again after it.
    plan, _, tree = setup_worker(tmp_path)
    with store.transaction(tmp_path) as doc:
        doc["workers"]["cx"].update({"ours": True, "token": "launch-id"})
    root = procs_mod.Proc(pid=400, ppid=1, cwd=str(tree), cpu=0, start=1, cmd="bash")
    kid = procs_mod.Proc(pid=500, ppid=400, cwd=str(tree), cpu=0, start=1, cmd="pytest")
    orphan = procs_mod.Proc(pid=500, ppid=1, cwd=str(tree), cpu=0, start=1, cmd="pytest")
    elapsed = [0.0]
    scans = iter([[root, kid], [orphan]])

    def run(argv):
        return (0, "", "") if argv[0] == "tmux" else engine.launch_mod.default_run(argv)

    world = engine.World(now=lambda: NOW, run=run, pane_has_session=lambda p, t: True,
                         pane_pid=lambda p: 400, scan=lambda: next(scans, [orphan]),
                         monotonic=lambda: elapsed[0],
                         sleep=lambda seconds: elapsed.__setitem__(0, elapsed[0] + seconds))
    with pytest.raises(engine.EngineError, match="500"):
        engine.worker_retire(plan, tmp_path, world, "cx")
    assert tree.exists()
    assert 2.9 <= elapsed[0] <= 3
