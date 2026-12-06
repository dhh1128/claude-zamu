"""A second assignment must not move the branch under unfinished work."""

from __future__ import annotations

import datetime as dt
import re
import shlex
import subprocess
from pathlib import Path
from types import SimpleNamespace

from fakes import git, make_repo
from zamu import cli, engine, store
from zamu.plan import parse


NOW = dt.datetime(2026, 12, 5, tzinfo=dt.timezone.utc)


def assignment(tmp_path: Path, monkeypatch, capsys, *, done: bool, dirty: bool = False):
    repo = make_repo(tmp_path, "app")
    plan = parse(f'[items.first]\ntitle="First"\nkind="build"\nrepo="{repo}"\noracle="manual"\n'
                 f'[items.second]\ntitle="Second"\nkind="build"\nrepo="{repo}"\noracle="manual"\n',
                 tmp_path / "plan.toml")
    old_tree = repo / ".worktrees" / "first"
    old_tree.parent.mkdir()
    git("-C", str(repo), "worktree", "add", "-q", "-b", "first", str(old_tree))
    world = engine.World(now=lambda: NOW, pane_exists=lambda pane: True)
    engine.worker_add(tmp_path, world, "worker", "codex", pane="%9", worktree=str(old_tree))
    engine.assign(plan, tmp_path, world, "first", "worker")
    if done:
        engine.mark(plan, tmp_path, world, "first", "done", "merged")
    if dirty:
        (old_tree / "unsaved.txt").write_text("keep me")
    monkeypatch.setattr(cli, "_load", lambda args: (plan, tmp_path))
    monkeypatch.setattr(cli, "world", lambda: world)
    assert cli.cmd_assign(SimpleNamespace(item="second", wid="worker", note="")) == 0
    return repo, old_tree, store.read(tmp_path), capsys.readouterr().out


def run_setup(doc: dict, repo: Path):
    commands = re.findall(r"`([^`]+)`", doc["items"]["second"]["assignment_setup"])
    assert len(commands) == 2
    for command in commands:
        argv = shlex.split(command)
        assert argv[0] == "git"
        git(*argv[1:])
    branch = subprocess.run(["git", "-C", str(repo), "config", "--get",
                             "branch.second.remote"], capture_output=True, text=True)
    assert branch.returncode == 1, "the new branch must not track origin"


def test_second_item_gets_fresh_worktree_while_first_is_active(tmp_path, monkeypatch, capsys):
    repo, old_tree, doc, output = assignment(tmp_path, monkeypatch, capsys, done=False)
    new_tree = repo / ".worktrees" / "second"
    assert doc["items"]["second"]["worktree"] == str(new_tree)
    assert doc["workers"]["worker"]["worktree"] == str(old_tree)
    assert f"worktree {new_tree}" in output
    assert f"git -C {repo} worktree add --no-track -b second {new_tree} origin/main" in output
    assert "on branch second" not in output.split("# Deliver this brief", 1)[1].split("worktree", 1)[0]
    assert git("-C", str(old_tree), "branch", "--show-current").strip() == "first"
    run_setup(doc, new_tree)
    assert git("-C", str(new_tree), "branch", "--show-current").strip() == "second"
    assert git("-C", str(old_tree), "branch", "--show-current").strip() == "first"


def test_finished_clean_item_can_reuse_its_worktree(tmp_path, monkeypatch, capsys):
    repo, old_tree, doc, output = assignment(tmp_path, monkeypatch, capsys, done=True)
    assert doc["items"]["second"]["worktree"] == str(old_tree)
    assert f"git -C {old_tree} switch --no-track -c second origin/main" in output
    assert git("-C", str(old_tree), "branch", "--show-current").strip() == "first"
    run_setup(doc, old_tree)
    assert git("-C", str(old_tree), "branch", "--show-current").strip() == "second"


def test_finished_dirty_item_gets_fresh_worktree(tmp_path, monkeypatch, capsys):
    repo, old_tree, doc, output = assignment(tmp_path, monkeypatch, capsys, done=True, dirty=True)
    new_tree = repo / ".worktrees" / "second"
    assert doc["items"]["second"]["worktree"] == str(new_tree)
    assert f"worktree {new_tree}" in output
    assert f"git -C {repo} worktree add --no-track -b second {new_tree} origin/main" in output
    assert (old_tree / "unsaved.txt").read_text() == "keep me"
