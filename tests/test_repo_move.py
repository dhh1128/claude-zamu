"""A live worker can be re-pointed after its repository is renamed."""

import datetime as dt
import subprocess

import pytest

from zamu import cli, engine, store
from zamu.config import Config
from zamu.plan import parse
from zamu.procs import Proc

NOW = dt.datetime(2026, 12, 21, tzinfo=dt.timezone.utc)


def git(*argv):
    result = subprocess.run(["git", *map(str, argv)], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    return result.stdout


class Coord:
    def __init__(self, tree, live=True):
        self.tree = tree
        self.live = live
        self.sent = []

    def board(self, repo):
        return [{"session_id": "sid", "pane": "%1", "engine": "claude",
                 "workdir": str(self.tree)}]

    def live_sessions(self, repo):
        return {"sid"} if self.live else set()

    def msg(self, repo, target, body, **kwargs):
        self.sent.append((repo, target, body))
        return True, "filed for worker"

    def merge_locked(self, repo):
        return False


def moved(tmp_path, before_move=None):
    old_repo = tmp_path / "old"
    old_repo.mkdir()
    git("-C", old_repo, "init", "-q")
    git("-C", old_repo, "config", "user.name", "Test")
    git("-C", old_repo, "config", "user.email", "test@example.com")
    (old_repo / "README").write_text("initial\n")
    git("-C", old_repo, "add", "README")
    git("-C", old_repo, "commit", "-qm", "initial")
    old_tree = old_repo / ".worktrees" / "a"
    old_tree.parent.mkdir()
    git("-C", old_repo, "worktree", "add", "-qb", "a", old_tree)
    path = tmp_path / "plan.toml"
    path.write_text(f'[items.a]\ntitle="A"\nkind="build"\nrepo="{old_repo}"\noracle="manual"\n')
    first_plan = parse(path.read_text(), path)
    with store.transaction(tmp_path) as doc:
        rec = {"state": "review", "worker": "live", "wid": "worker-a", "engine": "claude",
               "session": "sid", "token": "sid", "pane": "%1", "ours": True,
               "worktree": str(old_tree), "last_report": engine._iso(NOW)}
        doc["items"]["a"] = rec
        doc.setdefault("workers", {})["worker-a"] = {**rec, "items": ["a"]}
    if before_move:
        before_move(first_plan, old_tree)
    old_repo.rename(tmp_path / "new")
    new_repo = tmp_path / "new"
    new_tree = new_repo / ".worktrees" / "a"
    path.write_text(path.read_text().replace(str(old_repo), str(new_repo)))
    return first_plan, parse(path.read_text(), path), old_tree, new_tree


def world(tree, coord=None, *, pane_tree=True, board_tree=None):
    coord = coord or Coord(board_tree or tree)
    processes = [Proc(10, 0, str(tree), 0, 1, "sh sid"),
                 Proc(11, 10, str(tree), 0, 2, "claude --session-id sid")]
    return engine.World(coord=coord, now=lambda: NOW + dt.timedelta(hours=1),
                        pane_exists=lambda pane: True,
                        pane_has_session=lambda pane, token: pane_tree,
                        pane_cwd=lambda pane: str(tree), pane_pid=lambda pane: 10,
                        scan=lambda: processes, pane_activity=lambda pane: NOW.timestamp(),
                        pane_capture=lambda pane: "Review ready")


def test_repoint_repairs_git_and_restores_tell_and_park(tmp_path):
    def first_pass(plan, tree):
        engine.pulse(plan, tmp_path, Config(), world(tree))
        assert store.read(tmp_path)["items"]["a"]["worker"] == "live"
    old_plan, plan, old_tree, tree = moved(tmp_path, first_pass)
    stale = world(tree, Coord(old_tree, live=False), pane_tree=False)
    stale.scan = lambda: None
    engine.pulse(old_plan, tmp_path, Config(), stale)
    assert store.read(tmp_path)["items"]["a"]["worker"] == "dead"
    coord = Coord(tree)
    w = world(tree, coord)
    with pytest.raises(AssertionError):
        git("-C", tree, "status", "--porcelain")

    result = engine.worker_repoint(plan, tmp_path, w, "worker-a", str(tree))

    assert "repointed" in result
    assert store.read(tmp_path)["items"]["a"]["worktree"] == str(tree)
    assert store.read(tmp_path)["workers"]["worker-a"]["worktree"] == str(tree)
    assert not old_tree.exists()
    git("-C", tree, "status", "--porcelain")
    engine.tell(plan, tmp_path, w, "a", "Please review")
    assert coord.sent == [(str(tree.parent.parent), "sid", "Please review")]
    with store.transaction(tmp_path) as doc:
        doc["workers"]["worker-a"].pop("doorbell", None)  # worker consumed the tell
    def run(argv):
        if argv[:2] == ["tmux", "kill-window"]:
            return 0, "", ""
        result = subprocess.run(argv, capture_output=True, text=True)
        return result.returncode, result.stdout, result.stderr
    w.run = run
    assert engine.worker_park(plan, tmp_path, w, "worker-a").startswith("a parked")
    assert store.read(tmp_path)["items"]["a"]["parked"]["worktree"] == str(tree)


def test_repoint_cli_requires_a_new_worktree():
    parser = cli.build_parser()
    args = parser.parse_args(["worker", "repoint", "worker-a", "--worktree", "/new/.worktrees/a"])
    assert (args.action, args.wid, args.worktree) == ("repoint", "worker-a", "/new/.worktrees/a")
    with pytest.raises(SystemExit):
        parser.parse_args(["worker", "repoint", "worker-a"])


@pytest.mark.parametrize("bad", ["registration", "duplicate", "pane", "process"])
def test_repoint_refuses_disagreeing_identity_without_state_change(tmp_path, bad):
    _old_plan, plan, old_tree, tree = moved(tmp_path)
    w = world(tree, pane_tree=bad != "pane",
              board_tree=old_tree if bad == "registration" else None)
    if bad == "duplicate":
        w.coord.board = lambda repo: [{"session_id": "sid", "pane": "%1", "engine": "claude",
                                      "workdir": str(tree)}] * 2
    if bad == "process":
        w.scan = lambda: [Proc(10, 0, str(tree), 0, 1, "sh sid"),
                          Proc(11, 10, str(old_tree), 0, 2, "claude --session-id sid")]

    with pytest.raises(engine.EngineError):
        engine.worker_repoint(plan, tmp_path, w, "worker-a", str(tree))

    assert store.read(tmp_path)["items"]["a"]["worktree"] == str(old_tree)
