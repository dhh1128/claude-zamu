"""External PR review releases a worker slot and leaves its conversation resumable."""

import datetime as dt
import os

import pytest

from zamu import engine, graph, render, store, watch
from zamu.config import Config
from zamu.plan import PlanError, parse
from zamu.procs import Proc

NOW = dt.datetime(2026, 12, 3, 12, tzinfo=dt.timezone.utc)


def setup(tmp_path, *, external=True):
    repo = tmp_path / "repo"
    tree = repo / ".worktrees" / "a"
    tree.mkdir(parents=True)
    text = (f'[plan]\nmerged_by = "{"external" if external else "plan"}"\n'
            f'[items.a]\ntitle="A"\nkind="build"\nrepo="{repo}"\noracle="manual"\n')
    plan = parse(text, tmp_path / "plan.toml")
    with store.transaction(tmp_path) as doc:
        doc["items"]["a"] = {"state": "running", "engine": "claude", "session": "sid",
                             "token": "sid", "pane": "%1", "ours": True, "wid": "worker-a",
                             "worker": "live", "worktree": str(tree),
                             "last_report": engine._iso(NOW)}
        doc["workers"] = {"worker-a": {"items": ["a"], "engine": "claude",
                                         "session": "sid", "token": "sid", "pane": "%1",
                                         "ours": True, "worktree": str(tree), "worker": "live"}}
        doc["pm"] = {"repo": str(repo), "target": "pm", "pane": "%9"}
    return plan, tree


class Coord:
    def __init__(self):
        self.messages = []

    def msg(self, repo, target, text):
        self.messages.append(text)
        return True, ""

    def merge_locked(self, repo):
        return False

    def live_sessions(self, repo):
        return {"sid"}

    def live_target(self, repo, target):
        return True

    def open_asks(self, repo):
        return None  # this fixture cannot inspect the ask queue


def world(calls, coord=None, *, reporter=False, extra=False):
    def run(argv):
        calls.append(argv)
        return (0, "", "")
    ps = [Proc(1, 0, "/r", 1, 100, "sh"), Proc(2, 1, "/r", 2, 101, "claude")]
    if reporter:
        ps.append(Proc(os.getpid(), 2, "/r", 1, 102, "zamu report"))
    if extra:
        ps.append(Proc(987654, 2, "/r", 1, 103, "gh pr checks"))
    return engine.World(now=lambda: NOW, pane=lambda: "%1", run=run,
                        coord=coord or Coord(), scan=lambda: ps,
                        pane_pid=lambda pane: 1, pane_has_session=lambda pane, sid: True,
                        pane_activity=lambda pane: NOW.timestamp(),
                        pane_capture=lambda pane: "review ready")


def test_merged_by_inheritance_and_validation(tmp_path):
    p = parse('[plan]\nmerged_by="external"\n[items.a]\ntitle="A"\nkind="build"\nrepo="/r"\noracle="manual"\n'
              '[items.b]\ntitle="B"\nkind="build"\nrepo="/r"\noracle="manual"\nmerged_by="plan"\n', tmp_path / "plan.toml")
    assert p.items["a"].merged_by == "external"
    assert p.items["b"].merged_by == "plan"
    with pytest.raises(PlanError, match="merged_by"):
        parse('[plan]\nmerged_by="other"\n[items.a]\ntitle="A"\nkind="build"\nrepo="/r"\noracle="manual"\n', tmp_path / "plan.toml")


def test_review_report_parks_immediately_and_tells_pm_once(tmp_path):
    plan, tree = setup(tmp_path)
    calls, coord = [], Coord()
    result = engine.report(plan, tmp_path, world(calls, coord), "a", "review",
                           "Ready: https://github.com/o/r/pull/42")
    doc = store.read(tmp_path)
    assert result.startswith("a review")
    assert graph.states(plan, doc)["a"] == "parked"
    assert doc["items"]["a"]["parked"]["prior_state"] == "review"
    assert doc["items"]["a"]["parked"]["worktree"] == str(tree)
    assert engine.slots(plan, doc, Config())[0] == 0
    assert sum(c[:2] == ["tmux", "kill-window"] for c in calls) == 1
    assert len(coord.messages) == 1 and "https://github.com/o/r/pull/42" in coord.messages[0]
    assert engine.waits(plan, doc, NOW + dt.timedelta(hours=2)) == []


def test_parked_item_does_not_dump_park_record_keys_as_info(tmp_path):
    plan, _ = setup(tmp_path)
    engine.report(plan, tmp_path, world([]), "a", "review", "PR ready")
    board = render.board(plan, store.read(tmp_path), Config(), NOW)
    assert "parked: a (parked, waits on external PR review)" in board
    assert "info:" not in board


def test_manual_park_names_extra_process_blocking_it(tmp_path):
    plan, _ = setup(tmp_path, external=False)
    with store.transaction(tmp_path) as doc:
        doc["items"]["a"]["state"] = "review"
    with pytest.raises(engine.EngineError, match=r"extra process in pane tree: pid 987654 .*gh pr checks"):
        engine.worker_park(plan, tmp_path, world([], extra=True), "worker-a")


def test_manual_park_names_failed_pane_ownership_check(tmp_path):
    plan, _ = setup(tmp_path, external=False)
    with store.transaction(tmp_path) as doc:
        doc["items"]["a"]["state"] = "review"
    w = world([])
    w.pane_has_session = lambda pane, identity: False
    with pytest.raises(engine.EngineError, match=r"pane %1 ownership does not match recorded identity sid"):
        engine.worker_park(plan, tmp_path, w, "worker-a")


def test_manual_park_names_unread_worker_doorbell(tmp_path):
    plan, _ = setup(tmp_path, external=False)
    with store.transaction(tmp_path) as doc:
        doc["items"]["a"]["state"] = "review"
        doc["items"]["a"]["park_refusal"] = "previous refusal"
        doc["workers"]["worker-a"]["doorbell"] = {"state": "queued", "pane": "%1"}
    with pytest.raises(engine.EngineError, match="unread doorbell queued"):
        engine.worker_park(plan, tmp_path, world([]), "worker-a")


def test_reporter_process_does_not_block_park_but_other_work_does(tmp_path):
    plan, _ = setup(tmp_path)
    engine.report(plan, tmp_path, world([], reporter=True, extra=True), "a", "review", "PR")
    assert graph.states(plan, store.read(tmp_path))["a"] == "review"
    engine.park_due(plan, tmp_path, Config(), world([], reporter=False))
    assert graph.states(plan, store.read(tmp_path))["a"] == "parked"

    plan, _ = setup(tmp_path / "second")
    engine.report(plan, tmp_path / "second", world([], reporter=True), "a", "review", "PR")
    assert graph.states(plan, store.read(tmp_path / "second"))["a"] == "parked"


def test_manual_park_refuses_running_and_parks_review(tmp_path):
    plan, _ = setup(tmp_path, external=False)
    calls = []
    with pytest.raises(engine.EngineError, match="review"):
        engine.worker_park(plan, tmp_path, world(calls), "worker-a")
    assert not calls
    engine.report(plan, tmp_path, world(calls), "a", "review", "PR ready")
    w = world(calls)
    w.merge_locked = lambda repo: True
    assert engine.worker_park(plan, tmp_path, w, "worker-a").startswith("a parked")
    assert graph.states(plan, store.read(tmp_path))["a"] == "parked"


def test_review_park_ignores_merge_lock(tmp_path):
    plan, _ = setup(tmp_path)
    calls = []
    w = world(calls)
    w.merge_locked = lambda repo: True
    engine.report(plan, tmp_path, w, "a", "review", "PR ready")
    assert graph.states(plan, store.read(tmp_path))["a"] == "parked"


@pytest.mark.parametrize("bell_state", ["queued", "unconfirmed", "submitted"])
@pytest.mark.parametrize("legacy", [False, True])
def test_review_worker_with_unread_doorbell_is_not_parked(tmp_path, bell_state, legacy):
    plan, _ = setup(tmp_path)
    calls = []
    with store.transaction(tmp_path) as doc:
        doc["items"]["a"]["state"] = "review"
        doc["items"]["a"]["park_refusal"] = "previous refusal"
        if legacy:
            doc["items"]["a"].pop("wid")
            doc["workers"]["a"] = doc["workers"].pop("worker-a")
        worker = "a" if legacy else "worker-a"
        doc["workers"][worker]["doorbell"] = {"state": bell_state, "pane": "%1"}
    assert engine.park_due(plan, tmp_path, Config(), world(calls)) == []
    assert graph.states(plan, store.read(tmp_path))["a"] == "review"
    assert store.read(tmp_path)["items"]["a"]["park_refusal"] == "previous refusal"
    assert not any(call[:2] == ["tmux", "kill-window"] for call in calls)
    with store.transaction(tmp_path) as doc:
        doc["workers"][worker]["doorbell"].pop("state")
    assert engine.park_due(plan, tmp_path, Config(), world(calls)) == [
        "a parked: external PR review"]


def test_manual_park_groups_review_and_waiting_items(tmp_path):
    plan, tree = setup(tmp_path, external=False)
    plan = parse(
        f'[items.a]\ntitle="A"\nkind="build"\nrepo="{tree.parent.parent}"\noracle="manual"\n'
        f'[items.b]\ntitle="B"\nkind="build"\nrepo="{tree.parent.parent}"\noracle="manual"\n',
        tmp_path / "plan.toml")
    with store.transaction(tmp_path) as doc:
        doc["items"]["a"]["state"] = "review"
        doc["items"]["b"] = dict(doc["items"]["a"], state="running", waiting="awaiting approval")
        doc["workers"]["worker-a"]["items"].append("b")
    calls = []
    engine.worker_park(plan, tmp_path, world(calls), "worker-a")
    doc = store.read(tmp_path)
    assert graph.states(plan, doc) == {"a": "parked", "b": "parked"}
    assert doc["items"]["b"]["parked"]["prior_state"] == "running"
    assert engine.slots(plan, doc, Config())[0] == 0
    assert sum(c[:2] == ["tmux", "kill-window"] for c in calls) == 1


def test_external_review_is_absent_from_merge_queue(tmp_path):
    text = ('[plan]\nmerged_by="external"\n'
            '[items.a]\ntitle="A"\nkind="build"\nrepo="/r"\noracle="manual"\n'
            '[items.b]\ntitle="B"\nkind="build"\nrepo="/r"\noracle="manual"\nmerged_by="plan"\n'
            '[items.c]\ntitle="C"\nkind="build"\nrepo="/r"\noracle="manual"\nmerged_by="plan"\n')
    plan = parse(text, tmp_path / "plan.toml")
    assert graph.contention(plan, {i: "review" for i in plan.items}) == {"/r": ["b", "c"]}
    doc = {"items": {i: {"state": "review"} for i in plan.items}}
    assert any("merges queue in /r: b, c" in line
               for line in render.summary(plan, doc, Config(), NOW)["attention"])


def test_file_review_wakes_pm_once_and_parks_worker(tmp_path, monkeypatch):
    plan, tree = setup(tmp_path)
    (tmp_path / "plan.toml").write_text(
        f'[plan]\nmerged_by="external"\n[items.a]\ntitle="A"\nkind="build"\n'
        f'repo="{tree.parent.parent}"\noracle="manual"\n')
    report_file = tree / ".zamu" / "reports"
    report_file.parent.mkdir()
    report_file.write_text("2026-12-03T12:00:00+00:00 review https://github.com/o/r/pull/42\n")
    calls, coord = [], Coord()
    # The watcher owns the PM notice for reports it consumes from disk.
    tick = watch.tick(tmp_path, Config(), lambda: world(calls, coord), oracles_due=False,
                      launch=False)
    assert graph.states(plan, store.read(tmp_path))["a"] == "parked"
    assert len(coord.messages) == 1
    assert "https://github.com/o/r/pull/42" in coord.messages[0]
    assert any("a review" in change for change in tick.changes)


def test_watcher_preserves_file_waiting_line_in_its_one_notice(tmp_path):
    plan, tree = setup(tmp_path, external=False)
    (tmp_path / "plan.toml").write_text(
        f'[items.a]\ntitle="A"\nkind="build"\nrepo="{tree.parent.parent}"\n'
        'oracle="manual"\n')
    report_file = tree / ".zamu" / "reports"
    report_file.parent.mkdir()
    report_file.write_text("2026-12-03T12:00:00+00:00 waiting Daniel must approve Q-ABCD\n")
    calls, coord = [], Coord()
    watch.tick(tmp_path, Config(), lambda: world(calls, coord), oracles_due=False,
               launch=False)
    assert len(coord.messages) == 1
    assert "Daniel must approve Q-ABCD" in coord.messages[0]


def test_watcher_sends_non_external_done_file_line_once(tmp_path):
    plan, tree = setup(tmp_path, external=False)
    (tmp_path / "plan.toml").write_text(
        f'[items.a]\ntitle="A"\nkind="build"\nrepo="{tree.parent.parent}"\n'
        'oracle="manual"\n')
    report_file = tree / ".zamu" / "reports"
    report_file.parent.mkdir()
    report_file.write_text("2026-12-03T12:00:00+00:00 done PR ready for maintainer\n")
    calls, coord = [], Coord()
    watch.tick(tmp_path, Config(), lambda: world(calls, coord), oracles_due=False,
               launch=False)
    assert len(coord.messages) == 1
    assert "PR ready for maintainer" in coord.messages[0]
