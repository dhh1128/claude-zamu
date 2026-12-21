"""A reused worker can receive its next brief before moving to the new tree."""

from test_tell import FakeCoord, NOW, recorded, setup  # noqa: F401 -- shared fixture
from zamu import doorbell, engine, store
from zamu.config import Config
from zamu.plan import parse

import pytest

def test_tell_to_reused_worker_before_it_moves(setup):
    recorded(setup, "codex", "", "%9")
    plan, d = setup
    with store.transaction(d) as doc:
        doc["items"]["a"]["worktree"] = "/r/.worktrees/new"
        doc["workers"]["worker-1"]["worktree"] = "/r/.worktrees/old"
        doc["workers"]["worker-1"]["pending_worktree"] = "/r/.worktrees/new"
    coord = FakeCoord([{"session_id": "x", "pane": "%9", "engine": "codex", "workdir": "/r/.worktrees/old"}])
    world = engine.World(coord=coord, now=lambda: NOW, pane_exists=lambda pane: True)
    engine.tell(plan, d, world, "a", "Here is your next brief")
    assert coord.sent


def test_tell_accepts_registration_at_pending_tree(setup):
    recorded(setup, "codex", "", "%9")
    plan, d = setup
    with store.transaction(d) as doc:
        doc["items"]["a"]["worktree"] = "/r/.worktrees/new"
        doc["workers"]["worker-1"]["worktree"] = "/r/.worktrees/old"
        doc["workers"]["worker-1"]["pending_worktree"] = "/r/.worktrees/new"
    coord = FakeCoord([{"session_id": "x", "pane": "%9", "engine": "codex",
                        "workdir": "/r/.worktrees/new"}])
    world = engine.World(coord=coord, now=lambda: NOW, pane_exists=lambda pane: True)

    engine.tell(plan, d, world, "a", "Moved now")

    assert coord.sent == [("/r", "%9", "Moved now")]


def test_doorbell_rings_reused_worker_still_registered_at_old_tree(setup):
    recorded(setup, "codex", "", "%9")
    plan, d = setup
    with store.transaction(d) as doc:
        doc["items"]["a"]["worktree"] = "/r/.worktrees/new"
        doc["workers"]["worker-1"]["worktree"] = "/r/.worktrees/old"
        doc["workers"]["worker-1"]["pending_worktree"] = "/r/.worktrees/new"
    class BellCoord(FakeCoord):
        def unread_ids(self, repo, session):
            return {"m1"}
    coord = BellCoord([{"session_id": "x", "pane": "%9", "engine": "codex",
                       "workdir": "/r/.worktrees/old"}])
    sent = []
    world = engine.World(coord=coord, now=lambda: NOW, pane_exists=lambda pane: True,
                         pane_capture=lambda pane: "› Ask Codex to do anything",
                         pane_send=lambda pane, text: sent.append((pane, text)) or True)

    engine.tell(plan, d, world, "a", "Here is your next brief")
    engine.doorbell_pass(plan, d, world)

    assert sent == [("%9", doorbell.DOORBELL), ("%9", None)]


def test_tell_rejects_registration_outside_current_and_pending(setup):
    recorded(setup, "codex", "", "%9")
    plan, d = setup
    with store.transaction(d) as doc:
        doc["items"]["a"]["worktree"] = "/r/.worktrees/new"
        doc["workers"]["worker-1"]["worktree"] = "/r/.worktrees/old"
        doc["workers"]["worker-1"]["pending_worktree"] = "/r/.worktrees/new"
    coord = FakeCoord([{"session_id": "x", "pane": "%9", "engine": "codex",
                        "workdir": "/r/.worktrees/other"}])
    world = engine.World(coord=coord, now=lambda: NOW, pane_exists=lambda pane: True)

    with pytest.raises(engine.EngineError, match="registered worktree changed"):
        engine.tell(plan, d, world, "a", "Wrong tree")
    assert coord.sent == []


def pending_setup(tmp_path):
    repo = tmp_path / "repo"
    old = repo / ".worktrees" / "old"
    new = repo / ".worktrees" / "new"
    old.mkdir(parents=True)
    new.mkdir()
    plan = parse(f'[items.a]\ntitle="A"\nkind="build"\nrepo="{repo}"\noracle="manual"\n',
                 tmp_path / "plan.toml")
    with store.transaction(tmp_path) as doc:
        doc["items"]["a"] = {"state": "running", "wid": "worker-1", "engine": "codex",
                             "session": "", "pane": "%9", "worktree": str(new),
                             "worker": "live", "last_report": engine._iso(NOW)}
        doc["workers"] = {"worker-1": {"items": ["a"], "engine": "codex",
                                       "session": "", "pane": "%9", "worktree": str(old),
                                       "pending_worktree": str(new), "worker": "live"}}
    return plan, old, new


def test_pulse_promotes_pending_tree_from_registration_when_pane_cwd_stays_old(tmp_path):
    plan, old, new = pending_setup(tmp_path)
    coord = FakeCoord([{"session_id": "codex-sid", "pane": "%9", "engine": "codex",
                        "workdir": str(new)}])
    world = engine.World(coord=coord, now=lambda: NOW, pane_cwd=lambda pane: str(old),
                         pane_exists=lambda pane: True)

    engine.pulse(plan, tmp_path, Config(), world, oracles_due=False)

    worker = store.read(tmp_path)["workers"]["worker-1"]
    assert worker["worktree"] == str(new)
    assert "pending_worktree" not in worker


def test_report_promotes_pending_tree_without_registration_or_pane_cwd(tmp_path):
    plan, old, new = pending_setup(tmp_path)
    world = engine.World(coord=FakeCoord(None), now=lambda: NOW,
                         pane_cwd=lambda pane: str(old), pane=lambda: "%9",
                         cwd=lambda: str(new))

    engine.report(plan, tmp_path, world, "a", "running", "moved to new tree")

    assert store.read(tmp_path)["workers"]["worker-1"]["worktree"] == str(new)


@pytest.mark.parametrize("where", ["unreadable", "old", "other", "duplicate"])
def test_unproven_registration_does_not_promote_pending_tree(tmp_path, where):
    plan, old, new = pending_setup(tmp_path)
    rows = None if where == "unreadable" else [
        {"session_id": "codex-sid", "pane": "%9", "engine": "codex",
         "workdir": str(old if where == "old" else new.parent / "other" if where == "other" else new)}]
    if where == "duplicate":
        rows *= 2
    world = engine.World(coord=FakeCoord(rows), now=lambda: NOW,
                         pane_cwd=lambda pane: str(old), pane_exists=lambda pane: True)

    engine.pulse(plan, tmp_path, Config(), world, oracles_due=False)

    assert store.read(tmp_path)["workers"]["worker-1"]["worktree"] == str(old)
