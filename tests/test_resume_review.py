"""A parked review worker can resume work and receive its PM's message."""

from pathlib import Path

import pytest

from zamu import cli, engine, graph, store
from zamu.config import Config

from test_external_review import Coord, setup, world


def parked_review(tmp_path):
    plan, _ = setup(tmp_path)
    engine.report(plan, tmp_path, world([]), "a", "review", "PR needs review")
    assert graph.states(plan, store.read(tmp_path))["a"] == "parked"
    return plan


def launched_world(calls):
    w = world(calls)
    original = w.run
    w.run = lambda argv: ((0, "%2\n", "") if tuple(argv[:2]) == ("tmux", "new-window")
                          else original(argv))
    return w


def test_resumed_review_work_is_running_and_stays_live_until_next_report(tmp_path):
    plan = parked_review(tmp_path)
    calls = []
    w = launched_world(calls)
    ln, = engine.prepare(plan, tmp_path, Config(), w, ["a"], parked=True,
                         unblocked="maintainer requested edits")
    engine.commit_launch(plan, tmp_path, Config(), w, ln)
    doc = store.read(tmp_path)
    assert graph.states(plan, doc)["a"] == "running"
    assert doc["items"]["a"]["worker"] == "starting"
    assert doc["workers"]["worker-a"]["worker"] == "starting"
    assert doc["items"]["a"]["pane"] == "%2"
    assert doc["workers"]["worker-a"]["pane"] == "%2"
    assert engine.park_due(plan, tmp_path, Config(), w) == []
    assert not any(c[:2] == ["tmux", "kill-window"] for c in calls)
    w.coord.live_sessions = lambda repo: set()
    w.pane_has_session = lambda pane, session: pane == "%2" and session == "sid"
    engine.pulse(plan, tmp_path, Config(), w, oracles_due=False)
    doc = store.read(tmp_path)
    assert doc["items"]["a"]["worker"] == "live"
    assert doc["workers"]["worker-a"]["worker"] == "live"
    assert graph.states(plan, doc)["a"] == "running"
    engine.report(plan, tmp_path, w, "a", "waiting", "checking review feedback")
    assert engine.park_due(plan, tmp_path, Config(), w) == []
    assert graph.states(plan, store.read(tmp_path))["a"] == "running"


def test_resume_accepts_message_and_queues_tracked_delivery(tmp_path, monkeypatch, capsys):
    parser = cli.build_parser()
    args = parser.parse_args(["resume", "--plan", "p", "a", "Please address review",
                              "--unblocked", "new feedback"])
    assert args.message == "Please address review"
    after = parser.parse_args(["resume", "--plan", "p", "a", "--unblocked",
                               "new feedback", "--message", "Please address review"])
    assert after.message_opt == "Please address review"
    plan = parked_review(tmp_path)
    w = launched_world([])
    w.coord.board = lambda repo: []
    monkeypatch.setattr(cli, "_load", lambda _: (plan, tmp_path))
    monkeypatch.setattr(cli.config, "load", lambda: Config())
    monkeypatch.setattr(cli, "world", lambda: w)
    assert cli.cmd_resume(args) == 0
    assert "message queued" in capsys.readouterr().out
    assert store.read(tmp_path)["items"]["a"]["resume_message"] == "Please address review"

    class Mail(Coord):
        registered = False

        def board(self, repo):
            return ([{"session_id": "sid", "pane": "%2", "engine": "claude"}]
                    if self.registered else [])

        def msg(self, repo, target, text, **kwargs):
            self.messages.append(text)
            return True, "filed for worker"

        def unread_ids(self, repo, session):
            return {"mail-1"}

    mail = Mail()
    w.coord = mail
    w.pane_exists = lambda pane: True
    assert engine.deliver_resume_messages(plan, tmp_path, w) == []
    assert mail.messages == []
    mail.registered = True
    assert engine.deliver_resume_messages(plan, tmp_path, w) == ["a"]
    assert mail.messages == ["Please address review"]
    assert "resume_message" not in store.read(tmp_path)["items"]["a"]
    assert engine.deliver_resume_messages(plan, tmp_path, w) == []


def test_running_report_cannot_strand_a_parked_conversation(tmp_path):
    plan = parked_review(tmp_path)
    with pytest.raises(engine.EngineError, match="resume"):
        engine.report(plan, tmp_path, world([]), "a", "running", "I am working")
    assert graph.states(plan, store.read(tmp_path))["a"] == "parked"


def test_parked_item_still_accepts_non_running_reports(tmp_path):
    plan = parked_review(tmp_path)
    outcome = engine.report(plan, tmp_path, world([]), "a", "done", "maintainer merged PR")
    assert "claimed done" in outcome  # manual oracle still needs a mark
    rec = store.read(tmp_path)["items"]["a"]
    assert rec["worker"] == "parked"
    assert rec["parked"]["session"] == "sid"
    ln, = engine.prepare(plan, tmp_path, Config(), launched_world([]), ["a"], parked=True,
                         unblocked="continue after PM report")
    assert ln.resume


def test_legacy_parked_file_report_refusal_does_not_abort_pulse(tmp_path):
    plan = parked_review(tmp_path)
    with store.transaction(tmp_path) as doc:
        doc["items"]["a"]["state"] = "running"  # legacy line-274 mismatch
    tree = store.read(tmp_path)["items"]["a"]["worktree"]
    reports = Path(tree) / ".zamu" / "reports"
    reports.parent.mkdir(exist_ok=True)
    line = "2026-12-03T12:01:00+00:00 running stale report from parked pane\n"
    reports.write_text(line)
    w = world([])
    w.coord.live_sessions = lambda repo: set()
    engine.pulse(plan, tmp_path, Config(), w, oracles_due=False)
    rec = store.read(tmp_path)["items"]["a"]
    assert rec["report_offset"] == len(line.encode())
    assert len(rec["report_file_errors"]) == 1
    assert "resume" in rec["report_file_errors"][0]
    assert rec["worker"] == "dead"
    engine.pulse(plan, tmp_path, Config(), w, oracles_due=False)
    assert len(store.read(tmp_path)["items"]["a"]["report_file_errors"]) == 1


def test_legacy_running_parked_record_can_be_resumed(tmp_path):
    plan = parked_review(tmp_path)
    with store.transaction(tmp_path) as doc:
        doc["items"]["a"]["state"] = "running"
    w = launched_world([])
    cfg = Config(max_workers=1)
    assert engine.slots(plan, store.read(tmp_path), cfg)[0] == 0
    ln, = engine.prepare(plan, tmp_path, cfg, w, ["a"], parked=True,
                         unblocked="recover parked conversation")
    engine.commit_launch(plan, tmp_path, cfg, w, ln)
    rec = store.read(tmp_path)["items"]["a"]
    assert rec["state"] == "running"
    assert "parked" not in rec
    assert rec["worker"] == "starting"
