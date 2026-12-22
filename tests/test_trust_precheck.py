"""Claude workspace trust is checked before zamu creates a worktree or window."""

from __future__ import annotations

import datetime as dt
import json
import os
from pathlib import Path

import pytest

from zamu import engine, launch, store
from zamu.trust import workspace_trusted as real_workspace_trusted
from zamu.config import Config
from zamu.plan import parse

from fakes import make_repo


NOW = dt.datetime(2026, 12, 21, 12, tzinfo=dt.timezone.utc)


def test_trust_state_inherits_from_ancestor_in_each_account(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    parent = tmp_path / "repo"
    child = parent / ".worktrees" / "child"
    elsewhere = tmp_path / "elsewhere"
    (home / ".claude.json").write_text(json.dumps({"projects": {
        str(parent): {"hasTrustDialogAccepted": True},
        str(child): {"hasTrustDialogAccepted": False}}}))
    other = home / ".claude-tessera"
    other.mkdir()
    (other / ".claude.json").write_text(json.dumps({"projects": {
        str(parent): {"hasTrustDialogAccepted": True}}}))
    assert real_workspace_trusted("", str(parent), home=home) is True
    assert real_workspace_trusted("", str(child), home=home) is True
    assert real_workspace_trusted("", str(elsewhere), home=home) is False
    assert real_workspace_trusted(str(other), str(parent), home=home) is True
    assert real_workspace_trusted(str(other), str(child), home=home) is True
    assert real_workspace_trusted(str(other), str(elsewhere), home=home) is False
    (other / ".claude.json").write_text("not JSON")
    assert real_workspace_trusted(str(other), str(parent), home=home) is None


def test_malformed_ancestor_does_not_hide_trusted_parent(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    parent = tmp_path / "repo"
    child = parent / ".worktrees" / "child"
    (home / ".claude.json").write_text(json.dumps({"projects": {
        str(parent): {"hasTrustDialogAccepted": True},
        str(child): {"hasTrustDialogAccepted": "unknown"}}}))
    assert real_workspace_trusted("", str(child), home=home) is True
    (home / ".claude.json").write_text(json.dumps({"projects": {
        str(parent): {"hasTrustDialogAccepted": "unknown"},
        str(child): {"hasTrustDialogAccepted": False}}}))
    assert real_workspace_trusted("", str(child), home=home) is None


def test_trust_paths_are_normalized_without_resolving_symlinks(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    parent = tmp_path / "repo"
    child = parent / ".worktrees" / "child"
    (home / ".claude.json").write_text(json.dumps({"projects": {
        str(parent) + "/.": {"hasTrustDialogAccepted": True}}}))
    assert real_workspace_trusted("", str(child / ".." / "child"), home=home) is True


def test_worker_dry_run_refuses_untrusted_new_worktree_before_creation(tmp_path):
    repo = make_repo(tmp_path, "repo")
    account = tmp_path / "claude-tessera"
    plan = parse(f'[items.a]\ntitle="A"\nkind="build"\nrepo="{repo}"\n'
                 f'oracle="manual"\nclaude_config_dir="{account}"\n',
                 tmp_path / "plan.toml")
    checked = []
    def trust_check(config_dir, root):
        checked.append((config_dir, root))
        return False
    world = engine.World(now=lambda: NOW, workspace_trust=trust_check)
    worktree = repo / ".worktrees" / "a"
    with pytest.raises(engine.EngineError, match="not trusted") as error:
        engine.prepare(plan, tmp_path, Config(), world, ["a"])
    assert checked == [(str(account), str(worktree))]
    assert not worktree.exists()
    assert "git -C" in str(error.value) and "claude" in str(error.value)


def test_worker_commit_rechecks_trust_before_any_step(tmp_path):
    repo = make_repo(tmp_path, "repo")
    plan = parse(f'[items.a]\ntitle="A"\nkind="build"\nrepo="{repo}"\n'
                 'oracle="manual"\n', tmp_path / "plan.toml")
    answers = iter((True, False))
    world = engine.World(now=lambda: NOW,
                         workspace_trust=lambda account, root: next(answers))
    (launch,) = engine.prepare(plan, tmp_path, Config(), world, ["a"])
    with pytest.raises(engine.EngineError, match="not trusted"):
        engine.commit_launch(plan, tmp_path, Config(), world, launch)
    assert not (repo / ".worktrees" / "a").exists()
    assert not store.read(tmp_path)["items"].get("a", {}).get("pane")


def test_pm_dry_run_uses_directory_account_and_refuses_untrusted_repo(tmp_path, monkeypatch):
    monkeypatch.setattr(engine.Path, "home", lambda: tmp_path)
    code = tmp_path / "code"
    code.mkdir()
    repo = make_repo(code, "repo")
    account = tmp_path / "claude-tessera"
    (repo / ".claude-account").write_text(str(account))
    (tmp_path / "pm.md").write_text("PM brief")
    plan = parse(f'[items.a]\ntitle="A"\nkind="build"\nrepo="{repo}"\n'
                 'oracle="manual"\n', tmp_path / "plan.toml")
    checked = []
    def trust_check(config_dir, root):
        checked.append((config_dir, root))
        return False
    world = engine.World(now=lambda: NOW, cwd=lambda: str(repo),
                         workspace_trust=trust_check)
    cfg = Config(engines={"claude": ("claude-acct",)})
    with pytest.raises(engine.EngineError, match="not trusted"):
        engine.prepare_pm(plan, tmp_path, cfg, world, "start", "pm")
    assert checked == [(str(account), str(repo))]


def test_direct_claude_uses_effective_environment_account(tmp_path):
    repo = make_repo(tmp_path, "repo")
    plan = parse(f'[items.a]\ntitle="A"\nkind="build"\nrepo="{repo}"\n'
                 'oracle="manual"\n', tmp_path / "plan.toml")
    checked = []
    world = engine.World(now=lambda: NOW,
                         workspace_trust=lambda account, root: checked.append((account, root)) or False)
    with pytest.raises(engine.EngineError, match="not trusted"):
        engine.prepare(plan, tmp_path, Config(engines={"claude": ("claude",)}), world, ["a"])
    assert checked == [(os.environ["CLAUDE_CONFIG_DIR"],
                        str(repo / ".worktrees" / "a"))]


def test_tilde_default_account_uses_unset_environment_for_trust_and_launch(tmp_path):
    plan = parse('[items.a]\ntitle="A"\nkind="build"\nrepo="/repo"\n'
                 'oracle="manual"\n', tmp_path / "plan.toml")
    ln = launch.Launch("a", "sid", "/repo", "", False, claude_config_dir="~/.claude")
    world = engine.World(workspace_trust=lambda account, root: False)
    with pytest.raises(engine.EngineError) as error:
        engine._require_workspace_trust(ln, world)
    assert "env -u CLAUDE_CONFIG_DIR claude" in str(error.value)
    pm = launch.plan_pm_launch(plan, "/repo", "session", ("claude",), "~/.claude")
    worker = launch.plan_launch(plan, plan.items["a"], tmux_session="session",
                                claude=("claude",), default_branch="main",
                                worktree_exists=True, branch_exists=False,
                                config_dir="~/.claude")
    assert "env -u CLAUDE_CONFIG_DIR claude" in pm.steps[-1].shell()
    assert "env -u CLAUDE_CONFIG_DIR claude" in worker.steps[-1].shell()
