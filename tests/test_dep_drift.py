"""Dependency drift: a long-running PM and its workers learn which of their tools changed."""

from __future__ import annotations

import datetime as dt
import json
import os
from pathlib import Path

import pytest

from zamu import cli, config, deps, engine, launch, render, store, watch
from zamu.plan import PlanError, parse

from fakes import git

T0 = dt.datetime(2026, 12, 1, 12, 0, tzinfo=dt.timezone.utc)
ITEM = '[items.a]\ntitle="A"\nkind="build"\nrepo="/r"\noracle="manual"\n'


def commit(repo: Path, rel: str, text: str, msg: str) -> None:
    p = repo / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text)
    git("add", "-A", cwd=repo)
    git("commit", "-q", "-m", msg, cwd=repo)


class Box:
    """An account's config directory whose skills, hooks, CLAUDE.md import and CLI live in a
    git checkout called devenv, plus a plain settings.json and CLAUDE.md."""

    def __init__(self, tmp: Path):
        self.tmp = tmp
        self.repo = tmp / "devenv"
        git("init", "-q", "-b", "main", str(self.repo))
        commit(self.repo, "claude/skills/merge-pr/SKILL.md", "merge v1", "seed merge-pr")
        commit(self.repo, "claude/skills/zamu/SKILL.md", "zamu v1", "seed zamu")
        commit(self.repo, "claude/CLAUDE.core.md", "core v1", "seed core")
        commit(self.repo, "claude/hooks/guard", "#!/bin/sh\n", "seed hook")
        commit(self.repo, "pr-merge", "#!/bin/sh\n", "seed cli")
        commit(self.repo, "prmerge/run.py", "v1", "seed cli code")
        commit(self.repo, "box/unrelated.sh", "v1", "seed unrelated")
        self.cdir = tmp / "claude-config"
        (self.cdir / "skills").mkdir(parents=True)
        (self.cdir / "hooks").mkdir()
        (self.cdir / "skills" / "merge-pr").symlink_to(self.repo / "claude/skills/merge-pr")
        (self.cdir / "skills" / "zamu").symlink_to(self.repo / "claude/skills/zamu")
        (self.cdir / "hooks" / "guard").symlink_to(self.repo / "claude/hooks/guard")
        (self.cdir / "CLAUDE.md").write_text(f"# mine\n@{self.repo}/claude/CLAUDE.core.md\n")
        (self.cdir / "settings.json").write_text("{}")
        self.bin = tmp / "bin"
        self.bin.mkdir()
        (self.bin / "pr-merge").symlink_to(self.repo / "pr-merge")

    def which(self, name: str) -> str | None:
        p = self.bin / name
        return str(p) if p.exists() or p.is_symlink() else None

    def world(self, now=T0, **kw) -> engine.World:
        return engine.World(now=lambda: now, which=self.which,
                            dep_sources=lambda plan: deps.discover(
                                self.cdir, ("pr-merge",), self.which, plan.depends_on_tools),
                            **kw)


@pytest.fixture
def box(tmp_path, monkeypatch):
    # The suite's temp dir may sit inside a checkout; plain files must not resolve to it.
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path.parent))
    return Box(tmp_path)


def plan_at(tmp_path, extra=""):
    d = tmp_path / "plan"
    d.mkdir(exist_ok=True)
    text = "[plan]\n" + extra + ITEM
    (d / "plan.toml").write_text(text)
    return parse(text, d / "plan.toml", name="plan"), d


# --- discovery -------------------------------------------------------------------------------

def test_discovery_follows_symlinks_to_one_git_source_and_keeps_plain_files(box, tmp_path):
    plan, _ = plan_at(tmp_path)
    sources = {s.key: s for s in deps.discover(box.cdir, ("pr-merge",), box.which, ())}
    repo = os.path.realpath(box.repo)
    assert repo in sources and sources[repo].kind == "git"
    classes = {e.cls for e in sources[repo].entries}
    assert classes == {"skill:merge-pr", "skill:zamu", "session", "cli"}
    assert sources[os.path.realpath(box.cdir / "settings.json")].kind == "file"
    assert sources[os.path.realpath(box.cdir / "CLAUDE.md")].kind == "file"


def test_discovery_skips_skill_buckets_without_skill_text(box):
    for name in (".trash", "synced", "empty"):
        (box.cdir / "skills" / name).mkdir()
    (box.cdir / "skills" / ".hidden-skill").mkdir()
    (box.cdir / "skills" / ".hidden-skill" / "SKILL.md").write_text("hidden")
    (box.cdir / "skills" / "real").mkdir()
    (box.cdir / "skills" / "real" / "SKILL.md").write_text("real")
    classes = {e.cls for src in deps.discover(box.cdir, (), box.which) for e in src.entries}
    assert "skill:real" in classes
    assert not classes.intersection({"skill:.trash", "skill:synced", "skill:empty",
                                     "skill:.hidden-skill"})


def test_depends_on_tools_parses_and_adds_a_source(box, tmp_path):
    extra = tmp_path / "notes.md"
    extra.write_text("x")
    plan, _ = plan_at(tmp_path, f'depends_on_tools = ["{extra}"]\n')
    assert plan.depends_on_tools == (str(extra),)
    keys = {s.key for s in box.world().dep_sources(plan)}
    assert str(extra) in keys
    with pytest.raises(PlanError, match="depends_on_tools"):
        plan_at(tmp_path, "depends_on_tools = [3]\n")


# --- the PM ----------------------------------------------------------------------------------

def test_baseline_recorded_at_pm_start(box, tmp_path):
    plan, d = plan_at(tmp_path)
    out = engine.dep_baseline(plan, d, box.world())
    dd = store.read(d)["deps"]
    head = git("rev-parse", "HEAD", cwd=box.repo).strip()
    assert dd["base"][os.path.realpath(box.repo)] == {"head": head}
    assert dd["changes"] == {} and "recorded" in out
    assert render.board(plan, store.read(d), config.Config(), T0).count("tools:") == 0


def test_no_baseline_no_pm_report(box, tmp_path):
    plan, d = plan_at(tmp_path)
    commit(box.repo, "claude/CLAUDE.core.md", "core v2", "tighten core")
    assert engine.dep_pass(plan, d, box.world()) == ([], [])


@pytest.mark.parametrize("rel,cls,wakes", [
    ("claude/skills/merge-pr/SKILL.md", "skill: merge-pr", True),
    ("claude/CLAUDE.core.md", "session: CLAUDE.core.md", True),
    ("claude/hooks/guard", "session: guard", True),
    ("prmerge/run.py", "cli: devenv", False),
])
def test_each_class_is_detected_from_a_commit(box, tmp_path, rel, cls, wakes):
    plan, d = plan_at(tmp_path)
    w = box.world()
    engine.dep_baseline(plan, d, w)
    commit(box.repo, rel, "v2", "make it better")
    wake, quiet = engine.dep_pass(plan, d, w)
    lines = wake if wakes else quiet
    assert len(lines) == 1 and (quiet if wakes else wake) == []
    assert cls in lines[0] and "make it better" in lines[0]
    board = render.board(plan, store.read(d), config.Config(), T0)
    assert f"tools: 1 changed since PM start ({cls})" in board


def test_a_skill_change_says_where_to_read_it_and_a_session_change_says_hand_off(box, tmp_path):
    plan, d = plan_at(tmp_path)
    engine.dep_baseline(plan, d, box.world())
    commit(box.repo, "claude/skills/merge-pr/SKILL.md", "v2", "merge v2")
    commit(box.repo, "claude/CLAUDE.core.md", "v2", "core v2")
    (wake,), _ = engine.dep_pass(plan, d, box.world())
    assert f"read {os.path.realpath(box.repo)}/claude/skills/merge-pr/SKILL.md" in wake
    assert "continue-handoff at the next quiet point" in wake
    assert "merge v2" in wake and "core v2" in wake


def test_a_commit_outside_every_dependency_is_cli_in_a_checkout_with_a_cli(box, tmp_path):
    plan, d = plan_at(tmp_path)
    engine.dep_baseline(plan, d, box.world())
    commit(box.repo, "box/unrelated.sh", "v2", "box tweak")
    wake, quiet = engine.dep_pass(plan, d, box.world())
    assert wake == [] and len(quiet) == 1


def test_one_report_per_change(box, tmp_path):
    plan, d = plan_at(tmp_path)
    engine.dep_baseline(plan, d, box.world())
    commit(box.repo, "claude/CLAUDE.core.md", "v2", "core v2")
    assert len(engine.dep_pass(plan, d, box.world())[0]) == 1
    assert engine.dep_pass(plan, d, box.world()) == ([], [])
    commit(box.repo, "claude/skills/merge-pr/SKILL.md", "v2", "merge v2")
    (line,), _ = engine.dep_pass(plan, d, box.world())
    # The second report names only what is new; the board keeps both since the PM started.
    assert "merge v2" in line and "core v2" not in line and "session" not in line
    board = render.board(plan, store.read(d), config.Config(), T0)
    assert "tools: 1 changed since PM start (session: CLAUDE.core.md; skill: merge-pr)" in board


def test_rebaseline_clears_the_board(box, tmp_path, monkeypatch):
    plan, d = plan_at(tmp_path)
    engine.dep_baseline(plan, d, box.world())
    commit(box.repo, "claude/CLAUDE.core.md", "v2", "core v2")
    engine.dep_pass(plan, d, box.world())
    assert engine.deps_line(store.read(d))
    monkeypatch.setattr(cli, "world", box.world)
    monkeypatch.setattr(config, "resolve_plan_dir", lambda name: d)
    assert cli.main(["pm", "rebaseline", "plan"]) == 0
    assert engine.deps_line(store.read(d)) == ""
    assert engine.dep_pass(plan, d, box.world()) == ([], [])


def test_attach_records_the_baseline(box, tmp_path, monkeypatch):
    plan, d = plan_at(tmp_path)
    monkeypatch.setattr(cli, "world", box.world)
    monkeypatch.setattr(config, "resolve_plan_dir", lambda name: d)
    assert cli.main(["attach", "--plan", "plan", "--target", "plan-prj"]) == 0
    assert os.path.realpath(box.repo) in store.read(d)["deps"]["base"]


def test_non_git_file_change_is_detected_by_content_not_mtime(box, tmp_path):
    plan, d = plan_at(tmp_path)
    engine.dep_baseline(plan, d, box.world())
    s = box.cdir / "settings.json"
    os.utime(s, (1, 1))
    assert engine.dep_pass(plan, d, box.world()) == ([], [])
    s.write_text('{"hooks": {}}')
    (line,), _ = engine.dep_pass(plan, d, box.world())
    assert "settings.json changed (session: settings.json)" in line


def test_a_missing_source_is_reported_once_as_unreadable(box, tmp_path):
    missing = tmp_path / "nowhere"
    plan, d = plan_at(tmp_path, f'depends_on_tools = ["{missing}"]\n')
    out = engine.dep_baseline(plan, d, box.world())
    assert "unreadable: nowhere" in out
    (line,), _ = engine.dep_pass(plan, d, box.world())
    assert "unreadable" in line and "changed" not in line
    assert engine.dep_pass(plan, d, box.world()) == ([], [])
    assert "1 unreadable" in engine.deps_line(store.read(d))


def test_a_source_that_vanishes_after_baseline_is_unreadable_not_changed(box, tmp_path):
    plan, d = plan_at(tmp_path)
    engine.dep_baseline(plan, d, box.world())
    (box.cdir / "settings.json").unlink()
    (box.cdir / "settings.json").symlink_to(tmp_path / "missing.json")
    # Discovery no longer lists it (it does not exist), so nothing is said about it at all;
    # a git checkout that vanishes is still listed through its symlinks.
    os.rename(box.repo, tmp_path / "moved")
    wake, quiet = engine.dep_pass(plan, d, box.world())
    assert all("changed" not in ln for ln in wake + quiet)
    assert any("unreadable" in ln for ln in wake)


def test_watcher_reports_on_the_oracle_cadence_only(box, tmp_path, monkeypatch):
    plan, d = plan_at(tmp_path)
    engine.dep_baseline(plan, d, box.world())
    commit(box.repo, "claude/CLAUDE.core.md", "v2", "core v2")
    t = watch.tick(d, config.Config(), box.world, oracles_due=False, notify=False)
    assert not any("tools:" in c for c in t.changes)
    t = watch.tick(d, config.Config(), box.world, oracles_due=True, notify=False)
    assert any("tools: devenv changed" in c for c in t.changes)
    assert t.dep_notices and t.dep_notices[0][1] == os.path.realpath(box.repo)


def test_watcher_does_not_repeat_same_notice_to_same_pm_session(tmp_path, monkeypatch):
    plan, d = plan_at(tmp_path)
    sent = []
    class FakeCoord:
        def msg(self, repo, target, body):
            sent.append((target, body))
            return True, ""
    with store.transaction(d) as doc:
        doc["pm"] = {"repo": "/r", "target": "pm", "session": "session-one"}
    monkeypatch.setattr(engine, "check_pm", lambda *args: [])
    monkeypatch.setattr(render, "summary", lambda *args: {"attention": []})
    world = engine.World(now=lambda: T0, coord=FakeCoord())
    def deliver(line, version="v1", source="plugin:zamu"):
        t = watch.Tick(plan="plan", changes=[line],
                       dep_notices=[(line, source, version)])
        watch.finish_tick(t, plan, d, config.Config(), world, notify=True)
    deliver("tools: plugin changed (skill: zamu)")
    deliver("tools: plugin changed (skill: zamu)")
    assert len(sent) == 1
    deliver("tools: plugin changed (skill: zamu)", version="v2")
    assert len(sent) == 2
    deliver("tools: plugin changed (skill: merge-pr)", version="v3")
    assert len(sent) == 3
    with store.transaction(d) as doc:
        doc["pm"]["session"] = "session-two"
    deliver("tools: plugin changed (skill: merge-pr)")
    assert len(sent) == 4


def test_watcher_keeps_repeated_non_tool_news(tmp_path, monkeypatch):
    plan, d = plan_at(tmp_path)
    sent = []
    class FakeCoord:
        def msg(self, repo, target, body):
            sent.append(body)
            return True, ""
    with store.transaction(d) as doc:
        doc["pm"] = {"repo": "/r", "target": "pm", "session": "session-one"}
    monkeypatch.setattr(engine, "check_pm", lambda *args: [])
    monkeypatch.setattr(render, "summary", lambda *args: {"attention": []})
    world = engine.World(now=lambda: T0, coord=FakeCoord())
    for _ in range(2):
        t = watch.Tick(plan="plan", changes=["launched a (pane %1)"])
        watch.finish_tick(t, plan, d, config.Config(), world, notify=True)
    assert len(sent) == 2


def test_watcher_keeps_other_news_when_tool_notice_repeats(tmp_path, monkeypatch):
    plan, d = plan_at(tmp_path)
    sent = []
    class FakeCoord:
        def msg(self, repo, target, body):
            sent.append(body)
            return True, ""
    with store.transaction(d) as doc:
        doc["pm"] = {"repo": "/r", "target": "pm", "session": "session-one"}
    monkeypatch.setattr(engine, "check_pm", lambda *args: [])
    monkeypatch.setattr(render, "summary", lambda *args: {"attention": []})
    world = engine.World(now=lambda: T0, coord=FakeCoord())
    line = "tools: plugin changed (skill: zamu)"
    t = watch.Tick(plan="plan", changes=[line],
                   dep_notices=[(line, "plugin:zamu", "v1")])
    watch.finish_tick(t, plan, d, config.Config(), world, notify=True)
    t = watch.Tick(plan="plan", changes=[line, "new worker launched"],
                   dep_notices=[(line, "plugin:zamu", "v1")])
    watch.finish_tick(t, plan, d, config.Config(), world, notify=True)
    assert len(sent) == 2
    assert line not in sent[-1] and "new worker launched" in sent[-1]


def test_watcher_retries_a_notice_that_was_not_delivered(tmp_path, monkeypatch):
    plan, d = plan_at(tmp_path)
    attempts = []
    class FakeCoord:
        def msg(self, repo, target, body):
            attempts.append(body)
            return (False, "offline") if len(attempts) == 1 else (True, "")
    with store.transaction(d) as doc:
        doc["pm"] = {"repo": "/r", "target": "pm", "session": "session-one"}
    monkeypatch.setattr(engine, "check_pm", lambda *args: [])
    monkeypatch.setattr(render, "summary", lambda *args: {"attention": []})
    world = engine.World(now=lambda: T0, coord=FakeCoord())
    for _ in range(3):
        line = "tools: plugin changed (skill: zamu)"
        t = watch.Tick(plan="plan", changes=[line],
                       dep_notices=[(line, "plugin:zamu", "v1")])
        watch.finish_tick(t, plan, d, config.Config(), world, notify=True)
    assert len(attempts) == 2


# --- workers ---------------------------------------------------------------------------------

def worker(d: Path, state: str, base: dict) -> None:
    with store.transaction(d) as doc:
        doc.setdefault("items", {})["a"] = {"state": state, "session": "s1", "worker": "live",
                                            "deps_base": base, "worktree": "/r/.worktrees/a"}


@pytest.fixture
def told(monkeypatch):
    got = []

    def fake(plan, plan_dir, world, iid, text):
        got.append((iid, text))
        return "told"
    monkeypatch.setattr(engine, "tell", fake)
    return got


def test_worker_baseline_recorded_at_launch(box, tmp_path):
    plan, _ = plan_at(tmp_path)
    base = engine.worker_dep_baseline(plan, box.world())
    assert os.path.realpath(box.repo) in base


@pytest.mark.parametrize("state,skill,expect", [
    ("review", "merge-pr", True),
    ("running", "merge-pr", False),
    ("running", "zamu", True),
    ("review", "zamu", True),
])
def test_worker_told_only_when_its_step_uses_the_changed_skill(box, tmp_path, told, state,
                                                               skill, expect):
    plan, d = plan_at(tmp_path)
    worker(d, state, engine.worker_dep_baseline(plan, box.world()))
    commit(box.repo, f"claude/skills/{skill}/SKILL.md", "v2", f"{skill} v2")
    engine.dep_pass(plan, d, box.world())
    assert bool(told) == expect
    if expect:
        assert f"the {skill} skill changed" in told[0][1] and f"{skill} v2" in told[0][1]
        assert f"claude/skills/{skill}/SKILL.md" in told[0][1]
        engine.dep_pass(plan, d, box.world())
        assert len(told) == 1


def test_worker_not_told_about_session_or_cli_changes(box, tmp_path, told):
    plan, d = plan_at(tmp_path)
    worker(d, "review", engine.worker_dep_baseline(plan, box.world()))
    commit(box.repo, "claude/CLAUDE.core.md", "v2", "core v2")
    commit(box.repo, "prmerge/run.py", "v2", "cli v2")
    engine.dep_pass(plan, d, box.world())
    assert told == []


def test_worker_launched_after_the_change_is_not_told(box, tmp_path, told):
    plan, d = plan_at(tmp_path)
    commit(box.repo, "claude/skills/zamu/SKILL.md", "v2", "zamu v2")
    worker(d, "running", engine.worker_dep_baseline(plan, box.world()))
    engine.dep_pass(plan, d, box.world())
    assert told == []


def test_a_failed_tell_is_tried_again(box, tmp_path, monkeypatch):
    plan, d = plan_at(tmp_path)
    worker(d, "running", engine.worker_dep_baseline(plan, box.world()))
    commit(box.repo, "claude/skills/zamu/SKILL.md", "v2", "zamu v2")
    calls = []

    def flaky(plan, plan_dir, world, iid, text):
        calls.append(iid)
        if len(calls) == 1:
            raise engine.EngineError("not registered")
        return "told"
    monkeypatch.setattr(engine, "tell", flaky)
    engine.dep_pass(plan, d, box.world())
    engine.dep_pass(plan, d, box.world())
    engine.dep_pass(plan, d, box.world())
    assert calls == ["a", "a"]


# --- plugins ---------------------------------------------------------------------------------

def test_plugin_update_is_classified_from_its_marketplace_commits(box, tmp_path):
    market = tmp_path / "market"
    git("init", "-q", "-b", "main", str(market))
    commit(market, "skills/zamu/SKILL.md", "v1", "seed")
    old = git("rev-parse", "HEAD", cwd=market).strip()
    plugins = box.cdir / "plugins"
    plugins.mkdir()
    (plugins / "known_marketplaces.json").write_text(json.dumps(
        {"zamu": {"installLocation": str(market)}}))
    rec = plugins / "installed_plugins.json"

    def install(sha):
        path = tmp_path / "cache" / sha[:8]
        (path / "skills" / "zamu").mkdir(parents=True, exist_ok=True)
        rec.write_text(json.dumps({"plugins": {"zamu@zamu": [
            {"installPath": str(path), "gitCommitSha": sha}]}}))
        return path
    old_path = install(old)
    (old_path / "skills" / "zamu" / "SKILL.md").write_text("v1")
    plan, d = plan_at(tmp_path)
    engine.dep_baseline(plan, d, box.world())
    commit(market, "skills/zamu/SKILL.md", "v2", "zamu skill v2")
    commit(market, "zamu/engine.py", "v2", "engine v2")
    new = git("rev-parse", "HEAD", cwd=market).strip()
    path = install(new)
    (path / "skills" / "zamu" / "SKILL.md").write_text("v2")
    (line,), _ = engine.dep_pass(plan, d, box.world())
    assert "zamu@zamu changed (skill: zamu; cli: zamu@zamu)" in line
    assert f"read {path}/skills/zamu/SKILL.md" in line


def test_plugin_cache_bump_with_same_skill_and_hooks_is_quiet(box, tmp_path):
    plugins = box.cdir / "plugins"
    plugins.mkdir()
    rec = plugins / "installed_plugins.json"
    def install(version):
        path = tmp_path / f"cache-{version}"
        (path / "skills" / "zamu").mkdir(parents=True)
        (path / "skills" / "zamu" / "SKILL.md").write_text("same")
        (path / "hooks").mkdir()
        (path / "hooks" / "guard").write_text("same")
        rec.write_text(json.dumps({"plugins": {"zamu@zamu": [{"installPath": str(path),
                                                             "gitCommitSha": version}]}}))
        return path
    install("a")
    plan, d = plan_at(tmp_path)
    engine.dep_baseline(plan, d, box.world())
    install("b")
    wake, _ = engine.dep_pass(plan, d, box.world())
    assert wake == []
    assert "skill: zamu" not in engine.deps_line(store.read(d))
    assert "session:" not in engine.deps_line(store.read(d))


def test_plugin_installed_content_changes_even_when_recorded_sha_does_not(box, tmp_path, told):
    plugins = box.cdir / "plugins"
    plugins.mkdir()
    install = tmp_path / "cache"
    (install / "skills" / "zamu").mkdir(parents=True)
    skill = install / "skills" / "zamu" / "SKILL.md"
    skill.write_text("v1")
    (install / "hooks").mkdir()
    hook = install / "hooks" / "guard"
    hook.write_text("v1")
    (plugins / "installed_plugins.json").write_text(json.dumps({"plugins": {"zamu@zamu": [
        {"installPath": str(install), "gitCommitSha": "one"}]}}))
    plan, d = plan_at(tmp_path)
    engine.dep_baseline(plan, d, box.world())
    worker(d, "running", engine.worker_dep_baseline(plan, box.world()))
    skill.write_text("v2")
    hook.write_text("v2")
    first = []
    wake, _ = engine.dep_pass(plan, d, box.world(), pm_notices=first)
    line = next(ln for ln in wake if "zamu@zamu changed" in ln)
    assert "skill: zamu" in line and "session:" in line
    skill.write_text("v3")
    hook.write_text("v3")
    second = []
    wake, _ = engine.dep_pass(plan, d, box.world(), pm_notices=second)
    same_line = next(ln for ln in wake if "zamu@zamu changed" in ln)
    assert same_line == line
    assert first[0][1] == second[0][1] == "plugin:zamu@zamu"
    assert first[0][2] != second[0][2]
    assert len(told) == 2


def test_a_shared_marketplace_counts_only_this_plugins_commits(box, tmp_path):
    market = tmp_path / "market"
    git("init", "-q", "-b", "main", str(market))
    commit(market, "plugins/mine/skills/mine/SKILL.md", "v1", "seed")
    old = git("rev-parse", "HEAD", cwd=market).strip()
    plugins = box.cdir / "plugins"
    plugins.mkdir()
    (plugins / "known_marketplaces.json").write_text(json.dumps(
        {"official": {"installLocation": str(market)}}))
    rec = plugins / "installed_plugins.json"

    def install(sha):
        (tmp_path / sha[:8]).mkdir(exist_ok=True)
        rec.write_text(json.dumps({"plugins": {"mine@official": [
            {"installPath": str(tmp_path / sha[:8]), "gitCommitSha": sha}]}}))
    install(old)
    plan, d = plan_at(tmp_path)
    engine.dep_baseline(plan, d, box.world())
    commit(market, "plugins/other/skills/other/SKILL.md", "v1", "someone else's plugin")
    install(git("rev-parse", "HEAD", cwd=market).strip())
    assert engine.dep_pass(plan, d, box.world()) == ([], [])


# --- the first hostile review ----------------------------------------------------------------

def test_a_baselined_file_that_is_removed_is_said_once_as_no_longer_found(box, tmp_path):
    plan, d = plan_at(tmp_path)
    engine.dep_baseline(plan, d, box.world())
    (box.cdir / "settings.json").unlink()
    (line,), _ = engine.dep_pass(plan, d, box.world())
    assert "settings.json no longer found" in line and "changed" not in line
    assert engine.dep_pass(plan, d, box.world()) == ([], [])


def test_a_plugin_whose_install_is_gone_is_unreadable(tmp_path):
    rec = tmp_path / "installed_plugins.json"
    rec.write_text(json.dumps({"plugins": {"p@m": [{"installPath": str(tmp_path / "gone"),
                                                    "gitCommitSha": "abc"}]}}))
    src = deps.Source(key="plugin:p@m", kind="plugin", label="p@m", record=str(rec))
    assert deps.snapshot(src) is None


@pytest.mark.parametrize("body", ['{"plugins": ["bad"]}', '["x"]', '{"plugins": {"p@m": 3}}',
                                  '{"plugins": []}', "not json",
                                  '{"plugins": {"p@m": [{"installPath": "%s", '
                                  '"gitCommitSha": ["bad-sha"]}]}}'])
def test_wrong_shaped_plugin_records_are_unreadable_not_crashes_or_silence(tmp_path, body):
    (tmp_path / "plugins").mkdir()
    (tmp_path / "plugins" / "installed_plugins.json").write_text(
        body.replace("%s", str(tmp_path)))
    (tmp_path / "plugins" / "known_marketplaces.json").write_text('["bad"]')
    sources = deps.discover(tmp_path, (), lambda n: None)
    assert sources and all(deps.snapshot(s) is None for s in sources)


def test_a_change_another_pass_already_reported_is_not_said_again(box, tmp_path, monkeypatch):
    plan, d = plan_at(tmp_path)
    engine.dep_baseline(plan, d, box.world())
    commit(box.repo, "claude/CLAUDE.core.md", "v2", "core v2")
    real = engine._dep_snaps
    # Simulate the other pass: it records the new version between our read and our write.
    first = engine.dep_pass
    monkeypatch.setattr(engine, "_dep_snaps", lambda sources: (
        monkeypatch.setattr(engine, "_dep_snaps", real), real(sources),
        first(plan, d, box.world()))[1])
    assert engine.dep_pass(plan, d, box.world()) == ([], [])


def test_pm_dash_dash_rebaseline_is_accepted(box, tmp_path, monkeypatch):
    plan, d = plan_at(tmp_path)
    monkeypatch.setattr(cli, "world", box.world)
    monkeypatch.setattr(config, "resolve_plan_dir", lambda name: d)
    assert cli.main(["pm", "--rebaseline", "plan"]) == 0
    assert "deps" in store.read(d)


def test_the_service_carries_the_account_config_dir(tmp_path):
    _, _, _, unit = watch.service_files(tmp_path, {"CLAUDE_CONFIG_DIR": "/x/claude"})
    assert 'Environment="CLAUDE_CONFIG_DIR=/x/claude"' in unit
    assert "CLAUDE_CONFIG_DIR" in watch.SERVICE_ENV and "ZAMU_DEP_CLIS" in watch.SERVICE_ENV


def test_plan_account_is_parsed_for_first_pm_start(tmp_path):
    account = tmp_path / "other-account"
    repo = tmp_path / "pm-repo"
    plan, _ = plan_at(tmp_path, f'claude_config_dir = "{account}"\npm_repo = "{repo}"\n')
    assert plan.claude_config_dir == str(account)
    assert plan.pm_repo == str(repo)


def test_first_pm_start_uses_the_plans_repo_and_account(tmp_path):
    account = tmp_path / "account"
    repo = tmp_path / "pm-repo"
    plan, d = plan_at(tmp_path, f'claude_config_dir = "{account}"\npm_repo = "{repo}"\n')
    (d / "pm.md").write_text("PM brief")
    w = engine.World(now=lambda: T0, cwd=lambda: str(d))
    ln = engine.prepare_pm(plan, d, config.Config(engines={"claude": ("claude-acct",)}),
                           w, "start", "pm-session")
    assert ln.worktree == str(repo)
    assert ln.claude_config_dir == str(account)
    assert "-c" in ln.steps[0].argv and str(repo) in ln.steps[0].argv
    assert f"CLAUDE_CONFIG_DIR={account}" in ln.steps[0].argv
    assert "claude" in ln.steps[0].argv and "claude-acct" not in ln.steps[0].argv


def test_worker_account_marker_overrides_the_pm_account(tmp_path, monkeypatch):
    plan, d = plan_at(tmp_path, f'claude_config_dir = "{tmp_path / "pm"}"\n')
    fake_home = tmp_path / "home"
    monkeypatch.setattr(Path, "home", lambda: fake_home)
    worktrees = fake_home / "code" / "repo" / ".worktrees"
    worktrees.mkdir(parents=True)
    (worktrees / ".claude-account").write_text(str(fake_home / ".claude") + "\n")
    assert engine._worker_config_dir(plan, {}, plan.items["a"],
                                     str(worktrees / "a")) == str(fake_home / ".claude")


def test_worker_without_marker_uses_its_directory_account_not_the_pm_account(tmp_path,
                                                                               monkeypatch):
    fake_home = tmp_path / "home"
    monkeypatch.setattr(Path, "home", lambda: fake_home)
    repo = fake_home / "code" / "personal" / "app"
    repo.mkdir(parents=True)
    plan, _ = plan_at(tmp_path, f'claude_config_dir = "{fake_home / ".claude-tessera"}"\n')
    assert engine._worker_config_dir(plan, {}, plan.items["a"],
                                     str(repo / ".worktrees" / "a")) == str(fake_home / ".claude")


def test_plain_claude_without_marker_inherits_the_pm_account(tmp_path, monkeypatch):
    fake_home = tmp_path / "home"
    monkeypatch.setattr(Path, "home", lambda: fake_home)
    repo = fake_home / "code" / "personal" / "app"
    repo.mkdir(parents=True)
    pm_account = str(fake_home / ".claude-tessera")
    plan, _ = plan_at(tmp_path)
    doc = {"pm": {"claude_config_dir": pm_account}}
    assert engine._worker_config_dir(plan, doc, plan.items["a"],
                                     str(repo / ".worktrees" / "a"), False) == pm_account


def test_worker_directory_account_follows_simple_envrc(tmp_path, monkeypatch):
    fake_home = tmp_path / "home"
    monkeypatch.setattr(Path, "home", lambda: fake_home)
    root = fake_home / "code" / "tessera"
    root.mkdir(parents=True)
    (root / ".envrc").write_text('export CLAUDE_CONFIG_DIR="$HOME/.claude-tessera"\n')
    plan, _ = plan_at(tmp_path)
    assert engine._worker_config_dir(plan, {}, plan.items["a"],
                                     str(root / "app" / ".worktrees" / "a")) == str(
                                         fake_home / ".claude-tessera")


def test_worker_does_not_guess_an_unsupported_envrc_account(tmp_path, monkeypatch):
    fake_home = tmp_path / "home"
    monkeypatch.setattr(Path, "home", lambda: fake_home)
    root = fake_home / "code" / "special"
    root.mkdir(parents=True)
    (root / ".envrc").write_text('export CLAUDE_CONFIG_DIR="$HOME/.claude-special" extra\n')
    plan, _ = plan_at(tmp_path)
    assert engine._worker_config_dir(plan, {}, plan.items["a"],
                                     str(root / "app" / ".worktrees" / "a")) is None


def test_worker_launch_uses_its_recorded_account_without_directory_wrapper(tmp_path):
    plan, _ = plan_at(tmp_path)
    account = str(tmp_path / "worker-account")
    ln = launch.plan_launch(plan, plan.items["a"], tmux_session="pm",
                            claude=("claude-acct", "--flag"), default_branch="main",
                            worktree_exists=True, branch_exists=False, config_dir=account)
    argv = ln.steps[-1].argv
    assert f"CLAUDE_CONFIG_DIR={account}" in argv
    assert "claude" in argv and "claude-acct" not in argv
    assert ln.claude_config_dir == account


def test_relaunch_keeps_the_workers_recorded_account(tmp_path, monkeypatch):
    old = tmp_path / "original-account"
    new = tmp_path / "new-account"
    plan, d = plan_at(tmp_path, f'claude_config_dir = "{new}"\n')
    with store.transaction(d) as doc:
        doc["items"]["a"] = {"state": "running", "worker": "dead", "session": "sid",
                             "engine": "claude", "worktree": "/r/.worktrees/a",
                             "claude_config_dir": str(old)}
    monkeypatch.setattr(launch, "worktree_exists", lambda path: True)
    cfg = config.Config(engines={"claude": ("claude-acct",)})
    (ln,) = engine.prepare(plan, d, cfg, engine.World(), ["a"], relaunch=True)
    assert ln.claude_config_dir == str(old)
    assert f"CLAUDE_CONFIG_DIR={old}" in ln.steps[-1].argv


def test_watcher_uses_attached_pm_account_despite_its_own_environment(box, tmp_path, monkeypatch):
    plan, d = plan_at(tmp_path)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(box.cdir))
    w = engine.World(now=lambda: T0, which=box.which)
    engine.attach(d, w, "/r", "pm")
    engine.dep_baseline(plan, d, w)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "different-account"))
    assert engine.dep_pass(plan, d, w) == ([], [])
    assert engine.dep_pass(plan, d, w) == ([], [])
    assert not engine.deps_line(store.read(d))


def test_rebaseline_keeps_the_pm_account_when_called_from_another_account(box, tmp_path,
                                                                          monkeypatch):
    plan, d = plan_at(tmp_path)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(box.cdir))
    w = engine.World(now=lambda: T0, which=box.which)
    engine.attach(d, w, "/r", "pm")
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "different-account"))
    engine.dep_baseline(plan, d, w, why="rebaseline")
    for _ in range(2):
        result = watch.tick(d, config.Config(), lambda: w, oracles_due=True, notify=False)
        assert not any(line.startswith("tools:") for line in result.changes)
    assert store.read(d)["deps"]["config_dir"] == str(box.cdir)


def test_worker_uses_its_recorded_account_when_it_differs_from_pm(box, tmp_path, monkeypatch,
                                                                   told):
    plan, d = plan_at(tmp_path)
    other = tmp_path / "worker-account"
    skill = other / "skills" / "zamu"
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text("worker v1")
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(box.cdir))
    w = engine.World(now=lambda: T0, which=box.which)
    engine.attach(d, w, "/r", "pm")
    engine.dep_baseline(plan, d, w)
    base = engine.worker_dep_baseline(plan, w, str(other))
    worker(d, "running", base)
    with store.transaction(d) as doc:
        doc["items"]["a"]["claude_config_dir"] = str(other)
    (skill / "SKILL.md").write_text("worker v2")
    assert engine.dep_pass(plan, d, w)[0] == ["tools: told a its zamu skill changed"]
    assert len(told) == 1 and "worker-account" in told[0][1]
    assert engine.dep_pass(plan, d, w) == ([], [])


def test_pm_drift_survives_a_worker_on_another_account(box, tmp_path, monkeypatch):
    plan, d = plan_at(tmp_path)
    other = tmp_path / "worker-account"
    skill = other / "skills" / "zamu"
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text("worker v1")
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(box.cdir))
    w = engine.World(now=lambda: T0, which=box.which)
    engine.attach(d, w, "/r", "pm")
    engine.dep_baseline(plan, d, w)
    worker(d, "running", engine.worker_dep_baseline(plan, w, str(other)))
    with store.transaction(d) as doc:
        doc["items"]["a"]["claude_config_dir"] = str(other)
    commit(box.repo, "claude/CLAUDE.core.md", "core v2", "PM core change")
    wake, quiet = engine.dep_pass(plan, d, w)
    assert len(wake) == 1 and "PM core change" in wake[0] and quiet == []
    assert "1 changed since PM start" in engine.deps_line(store.read(d))
    assert engine.dep_pass(plan, d, w) == ([], [])


def test_worker_started_before_account_field_uses_its_worktree_marker(box, tmp_path,
                                                                       monkeypatch, told):
    plan, d = plan_at(tmp_path)
    other = tmp_path / "worker-account"
    skill = other / "skills" / "zamu"
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text("worker v1")
    fake_home = tmp_path / "home"
    monkeypatch.setattr(Path, "home", lambda: fake_home)
    worktrees = fake_home / "code" / "repo" / ".worktrees"
    worktrees.mkdir(parents=True)
    (worktrees / ".claude-account").write_text(str(other) + "\n")
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(box.cdir))
    w = engine.World(now=lambda: T0, which=box.which)
    engine.attach(d, w, "/r", "pm")
    engine.dep_baseline(plan, d, w)
    worker(d, "running", engine.worker_dep_baseline(plan, w, str(other)))
    with store.transaction(d) as doc:
        doc["items"]["a"]["worktree"] = str(worktrees / "a")
    (skill / "SKILL.md").write_text("worker v2")
    engine.dep_pass(plan, d, w)
    assert len(told) == 1 and "worker-account" in told[0][1]


def test_existing_source_not_reported_missing_when_other_root_is_discovered(box, tmp_path):
    plan, d = plan_at(tmp_path)
    engine.dep_baseline(plan, d, box.world())
    other = tmp_path / "another"
    other.mkdir()
    w = engine.World(now=lambda: T0, which=lambda name: None)
    with store.transaction(d) as doc:
        doc["deps"]["config_dir"] = str(other)
    wake, _ = engine.dep_pass(plan, d, w)
    assert all("no longer found" not in line for line in wake)


def test_account_mismatch_names_rebaseline_once(box, tmp_path):
    plan, d = plan_at(tmp_path)
    engine.dep_baseline(plan, d, box.world())
    with store.transaction(d) as doc:
        doc["pm"] = {"claude_config_dir": str(tmp_path / "other-account")}
    (line,), _ = engine.dep_pass(plan, d, box.world())
    assert "rebaseline" in line and "account" in line
    assert engine.dep_pass(plan, d, box.world()) == ([], [])


def test_pm_account_mismatch_still_tells_worker_about_its_skill(box, tmp_path,
                                                                 monkeypatch, told):
    plan, d = plan_at(tmp_path)
    other = tmp_path / "worker-account"
    skill = other / "skills" / "zamu"
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text("worker v1")
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(box.cdir))
    w = engine.World(now=lambda: T0, which=box.which)
    engine.attach(d, w, "/r", "pm")
    engine.dep_baseline(plan, d, w)
    worker(d, "running", engine.worker_dep_baseline(plan, w, str(other)))
    with store.transaction(d) as doc:
        doc["pm"]["claude_config_dir"] = str(tmp_path / "other-pm-account")
        doc["items"]["a"]["claude_config_dir"] = str(other)
    (skill / "SKILL.md").write_text("worker v2")
    wake, _ = engine.dep_pass(plan, d, w)
    assert any("rebaseline" in line for line in wake)
    assert any("told a its zamu skill changed" in line for line in wake)
    assert len(told) == 1


def test_resolved_account_clears_stale_notice_and_shows_real_drift(box, tmp_path,
                                                                   monkeypatch):
    plan, d = plan_at(tmp_path)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(box.cdir))
    w = engine.World(now=lambda: T0, which=box.which)
    engine.attach(d, w, "/r", "pm")
    engine.dep_baseline(plan, d, w)
    with store.transaction(d) as doc:
        doc["pm"]["claude_config_dir"] = str(tmp_path / "wrong-account")
    engine.dep_pass(plan, d, w)
    assert "rebaseline" in engine.deps_line(store.read(d))
    with store.transaction(d) as doc:
        doc["pm"]["claude_config_dir"] = str(box.cdir)
    commit(box.repo, "claude/CLAUDE.core.md", "core v2", "real change")
    wake, _ = engine.dep_pass(plan, d, w)
    assert any("real change" in line for line in wake)
    line = engine.deps_line(store.read(d))
    assert "changed since PM start" in line and "rebaseline" not in line


def test_baseline_retries_when_pm_account_changes_during_discovery(tmp_path, monkeypatch):
    plan, d = plan_at(tmp_path)
    old, new = str(tmp_path / "old"), str(tmp_path / "new")
    with store.transaction(d) as doc:
        doc["pm"] = {"claude_config_dir": old}
    accounts = []

    def discover(_plan, _world, account):
        accounts.append(account)
        if len(accounts) == 1:
            with store.transaction(d) as doc:
                doc["pm"]["claude_config_dir"] = new
        return []

    monkeypatch.setattr(engine, "dep_sources", discover)
    engine.dep_baseline(plan, d, engine.World(now=lambda: T0))
    assert accounts == [old, new]
    assert store.read(d)["deps"]["config_dir"] == new


def test_watcher_detects_real_pm_change_under_saved_account(box, tmp_path, monkeypatch):
    plan, d = plan_at(tmp_path)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(box.cdir))
    w = engine.World(now=lambda: T0, which=box.which)
    engine.attach(d, w, "/r", "pm")
    engine.dep_baseline(plan, d, w)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "watcher-account"))
    commit(box.repo, "claude/CLAUDE.core.md", "core v2", "real account change")
    wake, _ = engine.dep_pass(plan, d, w)
    assert len(wake) == 1 and "real account change" in wake[0]


def test_legacy_plugin_baseline_asks_for_account_instead_of_claiming_missing(tmp_path):
    plan, d = plan_at(tmp_path)
    with store.transaction(d) as doc:
        doc["deps"] = {"at": T0.isoformat(), "base": {"plugin:p@m": {"sha": "abc"}},
                       "seen": {"plugin:p@m": {"sha": "abc"}}, "changes": {},
                       "unreadable": [], "labels": {"plugin:p@m": "p@m"}}
    wake, _ = engine.dep_pass(plan, d, engine.World(now=lambda: T0, which=lambda name: None))
    assert len(wake) == 1 and "rebaseline" in wake[0]
    assert "no longer found" not in wake[0]
    assert engine.dep_pass(plan, d, engine.World(now=lambda: T0, which=lambda name: None)) == ([], [])


# --- the second hostile review ---------------------------------------------------------------

def test_a_lost_race_drops_only_its_own_source_even_with_identical_text(box, tmp_path, monkeypatch):
    plan, d = plan_at(tmp_path)
    engine.dep_baseline(plan, d, box.world())
    commit(box.repo, "claude/CLAUDE.core.md", "v2", "core v2")
    (box.cdir / "settings.json").write_text('{"a": 1}')
    real = engine._dep_snaps
    devenv = os.path.realpath(box.repo)

    def racing(sources):
        snaps = real(sources)
        with store.transaction(d) as doc:   # another pass records devenv's new version first
            doc["deps"]["seen"][devenv] = snaps[devenv]
        return snaps
    monkeypatch.setattr(engine, "_dep_snaps", racing)
    wake, _ = engine.dep_pass(plan, d, box.world())
    assert len(wake) == 1 and "settings.json changed" in wake[0]


def test_a_lost_race_does_not_repeat_an_unreadable_notice(box, tmp_path, monkeypatch):
    plan, d = plan_at(tmp_path)
    engine.dep_baseline(plan, d, box.world())
    (box.cdir / "settings.json").unlink()
    real = engine._dep_snaps
    key = os.path.realpath(box.cdir / "settings.json")

    def racing(sources):
        snaps = real(sources)
        with store.transaction(d) as doc:
            doc["deps"]["unreadable"] = [key]
        return snaps
    monkeypatch.setattr(engine, "_dep_snaps", racing)
    assert engine.dep_pass(plan, d, box.world()) == ([], [])
    assert store.read(d)["deps"]["unreadable"] == [key]


# --- the third hostile review ----------------------------------------------------------------

def test_a_repaired_plugin_record_clears_its_unreadable_notice(box, tmp_path):
    plugins = box.cdir / "plugins"
    plugins.mkdir()
    rec = plugins / "installed_plugins.json"
    rec.write_text("not json")
    plan, d = plan_at(tmp_path)
    engine.dep_baseline(plan, d, box.world())
    (line,), _ = engine.dep_pass(plan, d, box.world())
    assert "installed_plugins.json unreadable" in line
    rec.write_text('{"plugins": {}}')
    engine.dep_pass(plan, d, box.world())
    assert engine.deps_line(store.read(d)) == ""


def test_a_stale_readable_scan_keeps_a_newer_unreadable_notice(box, tmp_path, monkeypatch):
    plan, d = plan_at(tmp_path)
    engine.dep_baseline(plan, d, box.world())
    key = os.path.realpath(box.cdir / "settings.json")
    with store.transaction(d) as doc:
        doc["deps"]["unreadable"] = [key]   # an earlier pass found it unreadable
    real = engine.graph.states

    def racing(plan_, doc_):
        # Between this pass's read (settings.json readable again) and its write, a newer pass
        # found it unreadable once more and said so.
        with store.transaction(d) as doc:
            doc["deps"]["unreadable"] = [key]
            doc["deps"]["said_again"] = True
        return real(plan_, doc_)
    first = engine.dep_pass(plan, d, box.world())   # sees it readable: clears it
    assert store.read(d)["deps"]["unreadable"] == []
    with store.transaction(d) as doc:
        doc["deps"]["unreadable"] = []
    monkeypatch.setattr(engine.graph, "states", racing)
    engine.dep_pass(plan, d, box.world())
    assert store.read(d)["deps"]["unreadable"] == [key]
    assert first == ([], [])
