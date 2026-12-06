"""PM messages use the recorded worker identity and session-coord's inbox."""

from __future__ import annotations

import datetime as dt
import io
import sys

import pytest

from zamu import cli, engine, render, store
from zamu.coord import Coord
from zamu.plan import parse

NOW = dt.datetime(2026, 10, 14, 12, 0, tzinfo=dt.timezone.utc)


class FakeCoord:
    def __init__(self, rows, result=(True, "filed for worker")):
        self.rows = rows
        self.result = result
        self.sent = []
        self.worker_flags = []

    def board(self, repo):
        return self.rows

    def msg(self, repo, target, message, worker=False, no_ring=False):
        self.sent.append((repo, target, message))
        self.worker_flags.append(worker)
        return self.result


@pytest.fixture
def setup(tmp_path):
    path = tmp_path / "plan.toml"
    path.write_text('[items.a]\ntitle="A"\nkind="build"\nrepo="/r"\noracle="manual"\n')
    plan = parse(path.read_text(), path)
    return plan, tmp_path


def recorded(setup, engine_name, session, pane):
    _, d = setup
    with store.transaction(d) as doc:
        doc["items"]["a"] = {"state": "running", "wid": "worker-1", "engine": engine_name,
                             "session": session, "pane": pane}
        doc["workers"] = {"worker-1": {"engine": engine_name, "session": session,
                                       "pane": pane, "items": ["a"]}}


def test_claude_tell_uses_recorded_session_and_records_visible_event(setup):
    recorded(setup, "claude", "sid-1", "%5")
    coord = FakeCoord([{"session_id": "sid-1", "pane": "%5", "engine": "claude"}])
    world = engine.World(coord=coord, now=lambda: NOW, pane_exists=lambda pane: True)
    plan, d = setup
    text = "Please check the change in the dependency before landing. " + "x" * 50

    result = engine.tell(plan, d, world, "a", text)

    assert "filed" in result
    assert coord.sent == [("/r", "sid-1", text)]
    events = store.events(d, "a")
    assert events[-1]["what"] == "tell"
    assert events[-1]["t"] == NOW.isoformat()
    assert events[-1]["text"] == text[:80]
    assert f"last told {NOW.isoformat()}: {text[:80]}" in render.show(
        plan, store.read(d), "a", events)


def test_codex_tell_resolves_worker_id_to_registered_pane(setup):
    recorded(setup, "codex", "", "%9")
    coord = FakeCoord([{"session_id": "codex-sid", "pane": "%9", "engine": "codex"}])
    world = engine.World(coord=coord, now=lambda: NOW, pane_exists=lambda pane: True)
    plan, d = setup

    engine.tell(plan, d, world, "worker-1", "Review the tests")

    assert coord.sent == [("/r", "%9", "Review the tests")]
    assert store.events(d, "a")[-1]["what"] == "tell"


def test_codex_tell_prefers_recorded_session_to_pane(setup):
    recorded(setup, "codex", "", "%9")
    plan, d = setup
    with store.transaction(d) as doc:
        doc["items"]["a"]["codex_session"] = "codex-sid"
    coord = FakeCoord([{"session_id": "codex-sid", "pane": "%9", "engine": "codex"}])
    world = engine.World(coord=coord, now=lambda: NOW, pane_exists=lambda pane: True)

    engine.tell(plan, d, world, "a", "Review the tests")

    assert coord.sent == [("/r", "codex-sid", "Review the tests")]


def test_tell_refuses_a_pane_registered_in_a_different_worktree(setup):
    recorded(setup, "codex", "", "%9")
    plan, d = setup
    with store.transaction(d) as doc:
        doc["items"]["a"]["worktree"] = "/r/.worktrees/a"
    coord = FakeCoord([{"session_id": "other", "pane": "%9", "engine": "codex",
                        "workdir": "/r/.worktrees/other"}])
    world = engine.World(coord=coord, now=lambda: NOW, pane_exists=lambda pane: True)

    with pytest.raises(engine.EngineError, match="worktree changed"):
        engine.tell(plan, d, world, "a", "Hello")

    assert coord.sent == []


@pytest.mark.parametrize("rows,reason", [([], "not registered"), (None, "could not check")])
def test_tell_refuses_unregistered_or_unreadable_board_without_sending(setup, rows, reason):
    recorded(setup, "claude", "sid-1", "%5")
    coord = FakeCoord(rows)
    world = engine.World(coord=coord, now=lambda: NOW, pane_exists=lambda pane: True)
    plan, d = setup

    with pytest.raises(engine.EngineError, match=reason):
        engine.tell(plan, d, world, "a", "Hello")

    assert coord.sent == []
    assert store.events(d, "a") == []


def test_tell_refuses_dead_pane_even_if_board_has_stale_record(setup):
    recorded(setup, "codex", "", "%9")
    coord = FakeCoord([{"session_id": "codex-sid", "pane": "%9", "engine": "codex"}])
    world = engine.World(coord=coord, now=lambda: NOW, pane_exists=lambda pane: False)
    plan, d = setup

    with pytest.raises(engine.EngineError, match="pane %9 is gone"):
        engine.tell(plan, d, world, "a", "Hello")

    assert coord.sent == []
    assert store.events(d, "a") == []


def test_tell_refuses_when_pane_cannot_be_checked(setup):
    recorded(setup, "codex", "", "%9")
    coord = FakeCoord([{"session_id": "codex-sid", "pane": "%9", "engine": "codex"}])
    world = engine.World(coord=coord, now=lambda: NOW, pane_exists=lambda pane: None)
    plan, d = setup

    with pytest.raises(engine.EngineError, match="could not check pane %9"):
        engine.tell(plan, d, world, "a", "Hello")

    assert coord.sent == []


def test_tell_refuses_session_coord_delivery_failure(setup):
    recorded(setup, "claude", "sid-1", "%5")
    coord = FakeCoord([{"session_id": "sid-1", "pane": "%5"}],
                      (False, "no inbox for sid-1"))
    world = engine.World(coord=coord, now=lambda: NOW, pane_exists=lambda pane: True)
    plan, d = setup

    with pytest.raises(engine.EngineError, match="no inbox for sid-1"):
        engine.tell(plan, d, world, "a", "Hello")

    assert store.events(d, "a") == []


def test_tell_refuses_unregistered_direct_send_confirmation(setup):
    recorded(setup, "claude", "sid-1", "%5")
    coord = FakeCoord([{"session_id": "sid-1", "pane": "%5"}],
                      (True, "sent to sid-1 -- unregistered, so typed rather than filed"))
    world = engine.World(coord=coord, now=lambda: NOW, pane_exists=lambda pane: True)
    plan, d = setup

    with pytest.raises(engine.EngineError, match="unregistered"):
        engine.tell(plan, d, world, "a", "Hello")

    assert store.events(d, "a") == []


def test_cli_tell_accepts_plan_and_item(setup, monkeypatch, capsys):
    recorded(setup, "claude", "sid-1", "%5")
    coord = FakeCoord([{"session_id": "sid-1", "pane": "%5"}])
    monkeypatch.setattr(cli, "world", lambda: engine.World(
        coord=coord, now=lambda: NOW, pane_exists=lambda pane: True))
    _, d = setup

    assert cli.main(["tell", "--plan", str(d), "a", "Check the diff"]) == 0

    assert "told worker-1" in capsys.readouterr().out
    assert coord.sent == [("/r", "sid-1", "Check the diff")]


def test_cli_tell_reads_stdin_when_text_is_dash(setup, monkeypatch, capsys):
    recorded(setup, "claude", "sid-1", "%5")
    coord = FakeCoord([{"session_id": "sid-1", "pane": "%5"}])
    monkeypatch.setattr(cli, "world", lambda: engine.World(
        coord=coord, now=lambda: NOW, pane_exists=lambda pane: True))
    monkeypatch.setattr(sys, "stdin", io.StringIO("Please check the git merge result.\nThen report back.\n"))
    _, d = setup

    assert cli.main(["tell", "--plan", str(d), "a", "-"]) == 0

    assert "told worker-1" in capsys.readouterr().out
    assert coord.sent == [("/r", "sid-1", "Please check the git merge result.\nThen report back.\n")]
    assert store.events(d, "a")[-1]["text"].startswith("Please check the git merge result.")


def test_coord_reports_filed_mail_even_when_doorbell_refusal_is_on_stderr():
    coord = Coord(run=lambda argv: (0, "filed for worker", "the doorbell could not be rung"),
                  binary="session-coord")

    assert coord.msg("/r", "sid-1", "Hello") == (True, "filed for worker")


# A PM's rings to its own workers are charged to session-coord's per-worker budget, not to the
# PM's ordinary three an hour (2026-11-12): a merge sequence spent that budget on two workers
# and left the PM unable to ring a peer or give a worker its go signal.

def test_tell_charges_the_per_worker_budget(setup):
    recorded(setup, "claude", "sid-1", "%5")
    coord = FakeCoord([{"session_id": "sid-1", "pane": "%5", "engine": "claude"}])
    plan, d = setup
    engine.tell(plan, d, engine.World(coord=coord, now=lambda: NOW,
                                      pane_exists=lambda pane: True), "a", "go: merge now")
    assert coord.worker_flags == [True]


def test_coord_passes_worker_to_session_coord():
    seen = []
    coord = Coord(run=lambda argv: seen.append(argv) or (0, "filed for worker", ""),
                  binary="session-coord")
    assert coord.msg("/r", "sid-1", "Hello", worker=True)[0]
    assert seen == [["session-coord", "msg", "--repo", "/r", "--worker", "sid-1", "Hello"]]


def test_coord_omits_worker_by_default():
    seen = []
    coord = Coord(run=lambda argv: seen.append(argv) or (0, "filed for x", ""),
                  binary="session-coord")
    coord.msg("/r", "pm", "digest")
    assert "--worker" not in seen[0]


def test_coord_files_without_session_coord_ringing_for_zamu_path():
    seen = []
    coord = Coord(run=lambda argv: seen.append(argv) or (0, "filed for worker, and not rung", ""),
                  binary="session-coord")
    assert coord.msg("/r", "sid-1", "Hello", worker=True, no_ring=True)[0]
    assert "--no-ring" in seen[0]


def test_old_session_coord_rejecting_no_ring_retries_once_with_its_own_ring():
    seen = []

    def run(argv):
        seen.append(argv)
        if "--no-ring" in argv:
            return 2, "", "session-coord msg: error: unrecognized arguments: --no-ring"
        return 0, "filed for worker and rang (%5)", ""

    coord = Coord(run=run, binary="session-coord")
    assert coord.msg("/r", "sid-1", "Hello", worker=True, no_ring=True) == (
        True, "filed for worker and rang (%5)")
    assert len(seen) == 2 and "--no-ring" not in seen[1]


def test_old_session_coord_rejecting_both_optional_flags_falls_back_once_each():
    seen = []

    def run(argv):
        seen.append(argv)
        if "--no-ring" in argv:
            return 2, "", "session-coord msg: error: unrecognized arguments: --no-ring"
        if "--worker" in argv:
            return 2, "", "session-coord msg: error: unrecognized arguments: --worker"
        return 0, "filed for worker and rang (%5)", ""

    coord = Coord(run=run, binary="session-coord")
    assert coord.msg("/r", "sid-1", "Hello", worker=True, no_ring=True)[0]
    assert len(seen) == 3
    assert all("--no-ring" not in argv for argv in seen[1:])
    assert "--worker" not in seen[-1]


def test_coord_unread_ids_distinguishes_empty_from_unreadable():
    coord = Coord(run=lambda argv: (0, "#ids a b\nmail body\n", ""), binary="session-coord")
    assert coord.unread_ids("/r", "sid-1") == {"a", "b"}
    coord.run = lambda argv: (0, "#ids \nInbox empty\n", "")
    assert coord.unread_ids("/r", "sid-1") == set()
    coord.run = lambda argv: (2, "", "cannot read inbox")
    assert coord.unread_ids("/r", "sid-1") is None


def test_an_older_session_coord_without_worker_still_delivers():
    # The installed plugin can lag this repo. An argparse refusal of the flag files nothing,
    # so retrying without it cannot deliver twice; it only costs the PM's ordinary budget.
    seen = []

    def run(argv):
        seen.append(argv)
        if "--worker" in argv:
            return 2, "", "session-coord: error: unrecognized arguments: --worker"
        return 0, "filed for worker", ""

    coord = Coord(run=run, binary="session-coord")
    assert coord.msg("/r", "sid-1", "Hello", worker=True) == (True, "filed for worker")
    assert len(seen) == 2 and "--worker" not in seen[1]


def test_an_operational_error_naming_worker_is_not_retried():
    seen = []

    def run(argv):
        seen.append(argv)
        return 75, "", "session-coord: lock held on /tmp/pr--worker"

    coord = Coord(run=run, binary="session-coord")
    ok, _ = coord.msg("/r", "sid-1", "Hello", worker=True)
    assert not ok and len(seen) == 1
