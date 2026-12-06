"""A worker's saved base must be the commit its worktree actually started from."""

from pathlib import Path

from fakes import git, make_repo
from zamu import engine, launch, store
from zamu.config import Config
from zamu.plan import parse


def _plan(tmp_path: Path, repo: Path):
    return parse(f'[items.work]\ntitle="Work"\nkind="build"\nrepo="{repo}"\noracle="manual"\n',
                 tmp_path / "plan.toml")


def _launch(repo: Path):
    return launch.Launch("work", "session", str(repo / ".worktrees" / "work"),
                         "work", False, ())


def test_launch_saves_worktrees_actual_base_when_origin_moves_during_launch(tmp_path, monkeypatch):
    repo = make_repo(tmp_path, "app")
    plan = _plan(tmp_path, repo)
    worktree = Path(_launch(repo).worktree)
    worktree.parent.mkdir()
    original = git("rev-parse", "origin/main", cwd=repo).strip()

    def execute(ln, run):
        git("worktree", "add", "-q", "-b", "work", str(worktree), "origin/main", cwd=repo)
        (repo / "later").write_text("later\n")
        git("add", "later", cwd=repo)
        git("commit", "-q", "-m", "later", cwd=repo)
        git("push", "-q", "origin", "main", cwd=repo)
        return {"pane": "%1"}

    monkeypatch.setattr(launch, "execute", execute)
    monkeypatch.setattr(engine, "worker_dep_baseline", lambda plan, world: None)
    engine.commit_launch(plan, tmp_path, Config(), engine.World(), _launch(repo))
    assert store.read(tmp_path)["items"]["work"]["bases"][str(repo)]["commit"] == original


def test_unreadable_origin_during_launch_preserves_existing_base(tmp_path, monkeypatch):
    repo = make_repo(tmp_path, "app")
    plan = _plan(tmp_path, repo)
    original = git("rev-parse", "origin/main", cwd=repo).strip()
    with store.transaction(tmp_path) as doc:
        doc["items"]["work"] = {"bases": {str(repo): {"branch": "main", "commit": original}}}

    def execute(ln, run):
        git("remote", "set-url", "origin", str(tmp_path / "missing.git"), cwd=repo)
        return {"pane": "%1"}

    monkeypatch.setattr(launch, "execute", execute)
    monkeypatch.setattr(engine, "worker_dep_baseline", lambda plan, world: None)
    engine.commit_launch(plan, tmp_path, Config(), engine.World(), _launch(repo))
    assert store.read(tmp_path)["items"]["work"]["bases"][str(repo)]["commit"] == original


def test_assign_uses_existing_worktrees_base_after_origin_advances(tmp_path):
    repo = make_repo(tmp_path, "app")
    plan = _plan(tmp_path, repo)
    worktree = Path(_launch(repo).worktree)
    worktree.parent.mkdir()
    original = git("rev-parse", "origin/main", cwd=repo).strip()
    git("worktree", "add", "-q", "-b", "work", str(worktree), "origin/main", cwd=repo)
    (repo / "later").write_text("later\n")
    git("add", "later", cwd=repo)
    git("commit", "-q", "-m", "later", cwd=repo)
    git("push", "-q", "origin", "main", cwd=repo)
    world = engine.World()
    engine.worker_add(tmp_path, world, "worker", "subagent", worktree=str(worktree))
    engine.assign(plan, tmp_path, world, "work", "worker")
    assert store.read(tmp_path)["items"]["work"]["bases"][str(repo)]["commit"] == original


def test_assign_does_not_use_another_items_worktree_branch_as_its_base(tmp_path):
    repo = make_repo(tmp_path, "app")
    plan = _plan(tmp_path, repo)
    worktree = repo / ".worktrees" / "previous"
    worktree.parent.mkdir()
    git("worktree", "add", "-q", "-b", "previous", str(worktree), "origin/main", cwd=repo)
    (repo / "later").write_text("later\n")
    git("add", "later", cwd=repo)
    git("commit", "-q", "-m", "later", cwd=repo)
    git("push", "-q", "origin", "main", cwd=repo)
    current = git("rev-parse", "origin/main", cwd=repo).strip()
    world = engine.World()
    engine.worker_add(tmp_path, world, "worker", "subagent", worktree=str(worktree))
    engine.assign(plan, tmp_path, world, "work", "worker")
    assert store.read(tmp_path)["items"]["work"]["bases"][str(repo)]["commit"] == current
