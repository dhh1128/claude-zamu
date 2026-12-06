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
    assert doc["workers"]["worker"]["worktree"] == str(new_tree)
    assert f"worktree {new_tree}" in output
    assert f"git -C {repo} worktree add --no-track -b second {new_tree} origin/main" in output
    assert f"You are in the worktree {old_tree}" not in output
    assert f"Work in the worktree {new_tree} on branch second" in output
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


def test_third_item_reuses_clean_second_tree_after_fresh_second_assignment(tmp_path):
    repo = make_repo(tmp_path, "app")
    plan = parse("".join(f'[items.{iid}]\ntitle="{iid}"\nkind="build"\nrepo="{repo}"\noracle="manual"\n'
                         for iid in ("first", "second", "third")), tmp_path / "plan.toml")
    old_tree = repo / ".worktrees" / "first"
    old_tree.parent.mkdir()
    git("-C", str(repo), "worktree", "add", "-q", "-b", "first", str(old_tree))
    world = engine.World(now=lambda: NOW, pane_exists=lambda pane: True)
    engine.worker_add(tmp_path, world, "worker", "codex", pane="%9", worktree=str(old_tree))
    engine.assign(plan, tmp_path, world, "first", "worker")
    engine.assign(plan, tmp_path, world, "second", "worker")
    second_tree = repo / ".worktrees" / "second"
    doc = store.read(tmp_path)
    assert doc["workers"]["worker"]["worktree"] == str(second_tree)
    run_setup(doc, second_tree)
    engine.mark(plan, tmp_path, world, "first", "done", "merged")
    engine.mark(plan, tmp_path, world, "second", "done", "merged")
    engine.assign(plan, tmp_path, world, "third", "worker")
    doc = store.read(tmp_path)
    assert doc["items"]["third"]["worktree"] == str(second_tree)
    assert f"git -C {second_tree} switch --no-track -c third origin/main" in doc["items"]["third"]["assignment_setup"]


def test_previous_item_in_another_repo_gets_new_repo_worktree(tmp_path):
    first_repo = make_repo(tmp_path, "first-app")
    second_repo = make_repo(tmp_path, "second-app")
    plan = parse(f'[items.first]\ntitle="First"\nkind="build"\nrepo="{first_repo}"\noracle="manual"\n'
                 f'[items.second]\ntitle="Second"\nkind="build"\nrepo="{second_repo}"\noracle="manual"\n',
                 tmp_path / "plan.toml")
    old_tree = first_repo / ".worktrees" / "first"
    old_tree.parent.mkdir()
    git("-C", str(first_repo), "worktree", "add", "-q", "-b", "first", str(old_tree))
    world = engine.World(now=lambda: NOW, pane_exists=lambda pane: True)
    engine.worker_add(tmp_path, world, "worker", "codex", pane="%9", worktree=str(old_tree))
    engine.assign(plan, tmp_path, world, "first", "worker")
    engine.mark(plan, tmp_path, world, "first", "done", "merged")
    engine.assign(plan, tmp_path, world, "second", "worker")
    new_tree = second_repo / ".worktrees" / "second"
    doc = store.read(tmp_path)
    assert doc["items"]["second"]["worktree"] == str(new_tree)
    assert doc["workers"]["worker"]["worktree"] == str(new_tree)
    assert f"git -C {second_repo} worktree add --no-track -b second {new_tree} origin/main" in doc["items"]["second"]["assignment_setup"]


def test_unreadable_origin_names_exact_placeholder_to_replace(tmp_path):
    plan = parse('[items.first]\ntitle="First"\nkind="build"\nrepo="/missing"\noracle="manual"\n'
                 '[items.second]\ntitle="Second"\nkind="build"\nrepo="/missing"\noracle="manual"\n',
                 tmp_path / "plan.toml")
    world = engine.World(now=lambda: NOW, run=lambda argv: (1, "", "missing"))
    engine.worker_add(tmp_path, world, "worker", "subagent")
    engine.assign(plan, tmp_path, world, "first", "worker")
    engine.assign(plan, tmp_path, world, "second", "worker")
    setup = store.read(tmp_path)["items"]["second"]["assignment_setup"]
    assert "replace `origin/DEFAULT_BRANCH` with the fetched origin branch" in setup
    assert "origin/DEFAULT_BRANCH" in setup.split("run `git", 1)[1]
    assert "origin/main" not in setup


def test_status_exception_does_not_count_as_clean(tmp_path):
    repo = make_repo(tmp_path, "app")
    plan = parse(f'[items.first]\ntitle="First"\nkind="build"\nrepo="{repo}"\noracle="manual"\n'
                 f'[items.second]\ntitle="Second"\nkind="build"\nrepo="{repo}"\noracle="manual"\n',
                 tmp_path / "plan.toml")
    old_tree = repo / ".worktrees" / "first"
    old_tree.parent.mkdir()
    git("-C", str(repo), "worktree", "add", "-q", "-b", "first", str(old_tree))
    def run(argv):
        if "status" in argv:
            raise subprocess.TimeoutExpired(argv, 120)
        return engine.launch_mod.default_run(argv)
    world = engine.World(now=lambda: NOW, pane_exists=lambda pane: True, run=run)
    engine.worker_add(tmp_path, world, "worker", "codex", pane="%9", worktree=str(old_tree))
    engine.assign(plan, tmp_path, world, "first", "worker")
    engine.mark(plan, tmp_path, world, "first", "done", "merged")
    engine.assign(plan, tmp_path, world, "second", "worker")
    assert store.read(tmp_path)["items"]["second"]["worktree"] == str(repo / ".worktrees" / "second")


def test_explicit_item_base_overrides_origin_default(tmp_path):
    repo = make_repo(tmp_path, "app")
    git("-C", str(repo), "branch", "release")
    git("-C", str(repo), "push", "-q", "origin", "release")
    git("-C", str(repo), "fetch", "-q", "origin", "release")
    plan = parse(f'[items.first]\ntitle="First"\nkind="build"\nrepo="{repo}"\noracle="manual"\n'
                 f'[items.second]\ntitle="Second"\nkind="build"\nrepo="{repo}"\nbase="release"\noracle="manual"\n',
                 tmp_path / "plan.toml")
    old_tree = repo / ".worktrees" / "first"
    old_tree.parent.mkdir()
    git("-C", str(repo), "worktree", "add", "-q", "-b", "first", str(old_tree))
    world = engine.World(now=lambda: NOW, pane_exists=lambda pane: True)
    engine.worker_add(tmp_path, world, "worker", "codex", pane="%9", worktree=str(old_tree))
    engine.assign(plan, tmp_path, world, "first", "worker")
    engine.assign(plan, tmp_path, world, "second", "worker")
    setup = store.read(tmp_path)["items"]["second"]["assignment_setup"]
    assert "origin/release" in setup
    assert "origin/main" not in setup
