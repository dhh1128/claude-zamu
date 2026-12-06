"""Worker discoveries survive the worktree that produced them."""

from __future__ import annotations

import datetime as dt

import pytest

from fakes import make_repo, git
from zamu import engine, render, store
from zamu.config import Config
from zamu.launch import worker_prompt
from zamu.plan import parse

NOW = dt.datetime(2026, 12, 6, tzinfo=dt.timezone.utc)


def setup(tmp_path):
    repo = make_repo(tmp_path, "app")
    tree = repo / ".worktrees" / "a"
    tree.parent.mkdir()
    git("-C", str(repo), "worktree", "add", "-q", "-b", "a", str(tree))
    (tree / ".zamu").mkdir()
    (tree / ".zamu" / ".gitignore").write_text("*\n")
    plan_dir = tmp_path / "plan"
    plan_dir.mkdir()
    plan = parse(f'[items.a]\ntitle="A"\nkind="build"\nrepo="{repo}"\noracle="manual"\n',
                 plan_dir / "plan.toml")
    world = engine.World(now=lambda: NOW, scan=lambda: [], pane_exists=lambda p: False)
    with store.transaction(plan_dir) as doc:
        doc["items"]["a"] = {"state": "running", "worktree": str(tree), "wid": "w"}
        doc["workers"] = {"w": {"worker": "dead", "items": ["a"], "worktree": str(tree),
                                 "pane": ""}}
    return plan, plan_dir, tree, world


def test_prompt_and_show_name_absolute_plan_discoveries_path(tmp_path):
    plan, plan_dir, tree, world = setup(tmp_path)
    path = plan_dir / "discoveries" / "a.md"
    assert str(path) in worker_prompt(plan, plan.items["a"], str(tree), False)
    assert f"  discoveries {path}" not in render.show(plan, store.read(plan_dir), "a", [])
    path.parent.mkdir()
    path.write_text("A finding\n")
    assert f"  discoveries {path}" in render.show(plan, store.read(plan_dir), "a", [])


def test_command_report_copies_worktree_discoveries_and_updates_them(tmp_path):
    plan, plan_dir, tree, world = setup(tmp_path)
    source = tree / ".zamu" / "discoveries.md"
    source.write_text("First\n")
    engine.report(plan, plan_dir, world, "a", "running", "progress")
    dest = plan_dir / "discoveries" / "a.md"
    assert dest.read_text() == "First\n"
    source.write_text("First\nSecond\n")
    engine.report(plan, plan_dir, world, "a", "review", "PR open")
    assert dest.read_text() == "First\nSecond\n"


def test_file_report_copies_discoveries_before_consuming_line(tmp_path):
    plan, plan_dir, tree, world = setup(tmp_path)
    (tree / ".zamu" / "discoveries.md").write_text("Found it\n")
    (tree / ".zamu" / "reports").write_text("2026-12-06T00:00:00+00:00 running progress\n")
    engine.pulse(plan, plan_dir, Config(escalate="none"), world)
    assert (plan_dir / "discoveries" / "a.md").read_text() == "Found it\n"
    assert store.read(plan_dir)["items"]["a"]["last_line"] == "progress"


def test_retire_refuses_uncopied_discoveries_and_preserves_tree(tmp_path):
    plan, plan_dir, tree, world = setup(tmp_path)
    engine.mark(plan, plan_dir, world, "a", "done", "finished")
    source = tree / ".zamu" / "discoveries.md"
    source.write_text("Still here\n")
    with pytest.raises(engine.EngineError, match="discoveries"):
        engine.worker_retire(plan, plan_dir, world, "w")
    assert tree.exists()
    engine.report(plan, plan_dir, world, "a", "done", "finished")
    engine.mark(plan, plan_dir, world, "a", "done", "finished")
    assert "retired" in engine.worker_retire(plan, plan_dir, world, "w")
    assert not tree.exists()
    assert (plan_dir / "discoveries" / "a.md").read_text() == "Still here\n"


def test_retire_refuses_discoveries_changed_since_last_report(tmp_path):
    plan, plan_dir, tree, world = setup(tmp_path)
    source = tree / ".zamu" / "discoveries.md"
    source.write_text("First\n")
    engine.report(plan, plan_dir, world, "a", "done", "finished")
    engine.mark(plan, plan_dir, world, "a", "done", "finished")
    source.write_text("First\nUnreported\n")
    with pytest.raises(engine.EngineError, match="discoveries"):
        engine.worker_retire(plan, plan_dir, world, "w")
    assert tree.exists()


def test_retire_refuses_when_copied_file_was_removed(tmp_path):
    plan, plan_dir, tree, world = setup(tmp_path)
    source = tree / ".zamu" / "discoveries.md"
    source.write_text("First\n")
    engine.report(plan, plan_dir, world, "a", "done", "finished")
    engine.mark(plan, plan_dir, world, "a", "done", "finished")
    (plan_dir / "discoveries" / "a.md").unlink()
    with pytest.raises(engine.EngineError, match="uncopied discoveries"):
        engine.worker_retire(plan, plan_dir, world, "w")
    assert tree.exists()


def test_retire_refuses_when_plan_copy_no_longer_contains_discoveries(tmp_path):
    plan, plan_dir, tree, world = setup(tmp_path)
    source = tree / ".zamu" / "discoveries.md"
    source.write_text("First\n")
    engine.report(plan, plan_dir, world, "a", "done", "finished")
    engine.mark(plan, plan_dir, world, "a", "done", "finished")
    (plan_dir / "discoveries" / "a.md").write_text("Overwritten\n")
    with pytest.raises(engine.EngineError, match="uncopied discoveries"):
        engine.worker_retire(plan, plan_dir, world, "w")
    assert tree.exists()


def test_retire_uses_current_item_when_worker_reused_same_tree(tmp_path):
    plan, plan_dir, tree, world = setup(tmp_path)
    plan = parse(f'[items.a]\ntitle="A"\nkind="build"\nrepo="{tree.parent.parent}"\noracle="manual"\n'
                 f'[items.b]\ntitle="B"\nkind="build"\nrepo="{tree.parent.parent}"\noracle="manual"\n',
                 plan_dir / "plan.toml")
    with store.transaction(plan_dir) as doc:
        doc["items"]["a"]["state"] = "done"
        doc["items"]["b"] = {"state": "running", "worktree": str(tree), "wid": "w"}
        doc["workers"]["w"]["items"].append("b")
    (tree / ".zamu" / "discoveries.md").write_text("B finding\n")
    engine.report(plan, plan_dir, world, "b", "done", "finished")
    engine.mark(plan, plan_dir, world, "b", "done", "finished")
    assert "retired" in engine.worker_retire(plan, plan_dir, world, "w")
    assert (plan_dir / "discoveries" / "b.md").read_text() == "B finding\n"


def test_existing_plan_file_is_not_overwritten_by_fallback(tmp_path):
    plan, plan_dir, tree, world = setup(tmp_path)
    source = tree / ".zamu" / "discoveries.md"
    source.write_text("First\n")
    engine.report(plan, plan_dir, world, "a", "running", "first")
    dest = plan_dir / "discoveries" / "a.md"
    dest.write_text("First\nAdded in plan\n")
    with pytest.raises(engine.EngineError, match="reconcile"):
        engine.report(plan, plan_dir, world, "a", "running", "second")
    assert dest.read_text() == "First\nAdded in plan\n"
    source.write_text("First\nChanged in tree\n")
    with pytest.raises(engine.EngineError, match="reconcile"):
        engine.report(plan, plan_dir, world, "a", "running", "third")
    assert dest.read_text() == "First\nAdded in plan\n"


def test_file_report_waits_when_fallback_conflicts_with_plan_file(tmp_path):
    plan, plan_dir, tree, world = setup(tmp_path)
    source = tree / ".zamu" / "discoveries.md"
    source.write_text("Tree version\n")
    dest = plan_dir / "discoveries" / "a.md"
    dest.parent.mkdir()
    dest.write_text("Plan version\n")
    reports = tree / ".zamu" / "reports"
    reports.write_text("2026-12-06T00:00:00+00:00 running progress\n")
    engine.pulse(plan, plan_dir, Config(escalate="none"), world)
    rec = store.read(plan_dir)["items"]["a"]
    assert rec.get("report_offset", 0) == 0
    assert "reconcile" in rec["discovery_read_error"]
    assert any("reconcile" in line for line in render.summary(plan, store.read(plan_dir), Config(), NOW)["attention"])
    dest.write_text("Tree version\n")
    engine.pulse(plan, plan_dir, Config(escalate="none"), world)
    assert store.read(plan_dir)["items"]["a"]["last_line"] == "progress"


def test_discoveries_directory_is_copied_to_item_file(tmp_path):
    plan, plan_dir, tree, world = setup(tmp_path)
    source = tree / ".zamu" / "discoveries"
    source.mkdir()
    (source / "a.md").write_text("Directory note\n")
    engine.report(plan, plan_dir, world, "a", "running", "progress")
    assert (plan_dir / "discoveries" / "a.md").read_text() == "Directory note\n"


def test_destination_symlink_to_source_is_refused(tmp_path):
    plan, plan_dir, tree, world = setup(tmp_path)
    source = tree / ".zamu" / "discoveries.md"
    source.write_text("Finding\n")
    dest = plan_dir / "discoveries" / "a.md"
    dest.parent.mkdir()
    dest.symlink_to(source)
    with pytest.raises(engine.EngineError, match="symlink"):
        engine.report(plan, plan_dir, world, "a", "running", "progress")
    engine.mark(plan, plan_dir, world, "a", "done", "finished")
    with pytest.raises(engine.EngineError, match="discoveries"):
        engine.worker_retire(plan, plan_dir, world, "w")


def test_plan_symlink_to_tree_is_refused_without_fallback_source(tmp_path):
    plan, plan_dir, tree, world = setup(tmp_path)
    dest = plan_dir / "discoveries" / "a.md"
    dest.parent.mkdir()
    dest.symlink_to(tree / ".zamu" / ".gitignore")
    with pytest.raises(engine.EngineError, match="symlink"):
        engine.report(plan, plan_dir, world, "a", "running", "progress")
    engine.mark(plan, plan_dir, world, "a", "done", "finished")
    with pytest.raises(engine.EngineError, match="discoveries"):
        engine.worker_retire(plan, plan_dir, world, "w")


def test_destination_resolving_into_worktree_is_refused(tmp_path):
    plan, plan_dir, tree, world = setup(tmp_path)
    (tree / ".zamu" / "discoveries.md").write_text("Finding\n")
    (tree / "sink").mkdir()
    (plan_dir / "discoveries").symlink_to(tree / "sink", target_is_directory=True)
    with pytest.raises(engine.EngineError, match="worktree"):
        engine.report(plan, plan_dir, world, "a", "running", "progress")
    assert not (tree / "sink" / "a.md").exists()


def test_unreadable_source_is_not_treated_as_empty(tmp_path, monkeypatch):
    from zamu import discoveries

    plan, plan_dir, tree, world = setup(tmp_path)
    (tree / ".zamu" / "discoveries.md").write_text("Finding\n")
    real_scandir = discoveries.os.scandir

    def denied(path):
        if str(path) == str(tree / ".zamu"):
            raise PermissionError("cannot inspect")
        return real_scandir(path)

    monkeypatch.setattr(discoveries.os, "scandir", denied)
    with pytest.raises(engine.EngineError, match="cannot list discoveries"):
        engine.report(plan, plan_dir, world, "a", "running", "progress")
    engine.mark(plan, plan_dir, world, "a", "done", "finished")
    with pytest.raises(engine.EngineError, match="cannot inspect.*discoveries"):
        engine.worker_retire(plan, plan_dir, world, "w")
    assert tree.exists()


def test_removed_fallback_file_does_not_erase_earlier_discoveries(tmp_path):
    plan, plan_dir, tree, world = setup(tmp_path)
    source = tree / ".zamu" / "discoveries"
    source.mkdir()
    (source / "a.md").write_text("First\n")
    (source / "b.md").write_text("Second\n")
    engine.report(plan, plan_dir, world, "a", "running", "first")
    dest = plan_dir / "discoveries" / "a.md"
    assert "First" in dest.read_text() and "Second" in dest.read_text()
    (source / "b.md").unlink()
    engine.report(plan, plan_dir, world, "a", "running", "second")
    assert "First" in dest.read_text() and "Second" in dest.read_text()


def test_shortened_or_rewritten_source_keeps_earlier_text(tmp_path):
    plan, plan_dir, tree, world = setup(tmp_path)
    source = tree / ".zamu" / "discoveries.md"
    source.write_text("First\nSecond\n")
    engine.report(plan, plan_dir, world, "a", "running", "first")
    dest = plan_dir / "discoveries" / "a.md"
    source.write_text("First\n")
    engine.report(plan, plan_dir, world, "a", "running", "shortened")
    assert "Second" in dest.read_text()
    source.write_text("Different note\n")
    engine.report(plan, plan_dir, world, "a", "running", "rewritten")
    assert "Second" in dest.read_text() and "Different note" in dest.read_text()


def test_empty_report_file_with_existing_report_path_does_not_crash(tmp_path):
    plan, plan_dir, tree, world = setup(tmp_path)
    reports = tree / ".zamu" / "reports"
    reports.write_text("")
    with store.transaction(plan_dir) as doc:
        doc["items"]["a"]["report_path"] = str(reports)
    engine.pulse(plan, plan_dir, Config(escalate="none"), world)
    assert store.read(plan_dir)["items"]["a"].get("report_offset", 0) == 0


def test_first_line_copy_failure_with_existing_report_path_keeps_offset(tmp_path):
    plan, plan_dir, tree, world = setup(tmp_path)
    (tree / ".zamu" / "discoveries.md").write_text("Tree\n")
    dest = plan_dir / "discoveries" / "a.md"
    dest.parent.mkdir()
    dest.write_text("Plan\n")
    reports = tree / ".zamu" / "reports"
    reports.write_text("2026-12-06T00:00:00+00:00 running progress\n")
    with store.transaction(plan_dir) as doc:
        doc["items"]["a"]["report_path"] = str(reports)
    engine.pulse(plan, plan_dir, Config(escalate="none"), world)
    assert store.read(plan_dir)["items"]["a"].get("report_offset", 0) == 0
    assert "reconcile" in render.show(plan, store.read(plan_dir), "a", [])


def test_unterminated_report_waits_before_copying_discoveries(tmp_path):
    plan, plan_dir, tree, world = setup(tmp_path)
    (tree / ".zamu" / "discoveries.md").write_text("Finding\n")
    reports = tree / ".zamu" / "reports"
    reports.write_text("2026-12-06T00:00:00+00:00 running progress")
    engine.pulse(plan, plan_dir, Config(escalate="none"), world)
    assert not (plan_dir / "discoveries" / "a.md").exists()
    assert store.read(plan_dir)["items"]["a"].get("report_offset", 0) == 0
    with reports.open("a") as output:
        output.write("\n")
    engine.pulse(plan, plan_dir, Config(escalate="none"), world)
    assert (plan_dir / "discoveries" / "a.md").read_text() == "Finding\n"
    assert store.read(plan_dir)["items"]["a"]["last_line"] == "progress"


def test_partial_consumption_retries_only_failed_line(tmp_path, monkeypatch):
    from zamu import discoveries

    plan, plan_dir, tree, world = setup(tmp_path)
    reports = tree / ".zamu" / "reports"
    reports.write_text("2026-12-06T00:00:00+00:00 running first\n"
                       "2026-12-06T00:01:00+00:00 running second\n")
    real_copy = discoveries.copy
    calls = 0

    def fail_second(*args):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise discoveries.DiscoveryError("copy interrupted")
        return real_copy(*args)

    monkeypatch.setattr(discoveries, "copy", fail_second)
    engine.pulse(plan, plan_dir, Config(escalate="none"), world)
    rec = store.read(plan_dir)["items"]["a"]
    assert rec["last_line"] == "first"
    assert rec["report_offset"] == reports.read_bytes().index(b"2026-12-06T00:01")
    assert "copy interrupted" in rec["discovery_read_error"]
    monkeypatch.setattr(discoveries, "copy", real_copy)
    engine.pulse(plan, plan_dir, Config(escalate="none"), world)
    assert store.read(plan_dir)["items"]["a"]["last_line"] == "second"
    assert [e["line"] for e in store.events(plan_dir, "a") if e["what"] == "report"] == ["first", "second"]


def test_replaced_report_after_partial_failure_starts_from_new_prefix(tmp_path, monkeypatch):
    from zamu import discoveries

    plan, plan_dir, tree, world = setup(tmp_path)
    reports = tree / ".zamu" / "reports"
    reports.write_text("2026-12-06T00:00:00+00:00 running first\n"
                       "2026-12-06T00:01:00+00:00 running second\n")
    real_copy = discoveries.copy
    calls = 0

    def fail_second(*args):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise discoveries.DiscoveryError("copy interrupted")
        return real_copy(*args)

    monkeypatch.setattr(discoveries, "copy", fail_second)
    engine.pulse(plan, plan_dir, Config(escalate="none"), world)
    monkeypatch.setattr(discoveries, "copy", real_copy)
    reports.unlink()
    reports.write_text("2026-12-06T00:02:00+00:00 running replacement\n")
    engine.pulse(plan, plan_dir, Config(escalate="none"), world)
    assert store.read(plan_dir)["items"]["a"]["last_line"] == "replacement"
    assert [e["line"] for e in store.events(plan_dir, "a") if e["what"] == "report"] == ["first", "replacement"]
