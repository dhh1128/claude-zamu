"""The sender owns an actual ring, rather than treating filed mail as one."""

from __future__ import annotations

import datetime as dt
from pathlib import Path

from zamu import doorbell, engine, render, store
from zamu.config import Config
from zamu.plan import parse

NOW = dt.datetime(2026, 12, 6, 12, tzinfo=dt.timezone.utc)
FIXTURE = Path(__file__).parent / "fixtures" / "codex_doorbell_pending.txt"


class Coord:
    def __init__(self):
        self.ids = {"m1"}
        self.sent = []

    def board(self, repo):
        return [{"session_id": "sid", "pane": "%9", "engine": "codex"}]

    def msg(self, repo, target, text, worker=False, no_ring=False):
        self.sent.append((text, worker, no_ring))
        self.ids.add(f"m{len(self.sent)}")
        return True, "filed for worker, and not rung"

    def unread_ids(self, repo, session):
        return set(self.ids)


def setup(tmp_path):
    path = tmp_path / "plan.toml"
    path.write_text('[items.a]\ntitle="A"\nkind="build"\nrepo="/r"\noracle="manual"\n')
    plan = parse(path.read_text(), path)
    with store.transaction(tmp_path) as doc:
        doc["items"]["a"] = {"state": "review", "wid": "w", "engine": "codex",
                             "session": "sid", "pane": "%9"}
        doc["workers"] = {"w": {"engine": "codex", "session": "sid", "pane": "%9",
                                "items": ["a"]}}
    return plan, tmp_path


def world(coord, capture="› Ask Codex to do anything", now=NOW):
    sent = []
    w = engine.World(coord=coord, now=lambda: now, pane_exists=lambda p: True,
                     pane_capture=lambda p: capture, pane_send=lambda p, text: sent.append((p, text)) or True)
    return w, sent


def test_real_codex_composer_fixture_is_exact_pending_input():
    assert doorbell.composer(FIXTURE.read_text()) == "exact"
    assert doorbell.composer(FIXTURE.read_text().replace(
        ">>> session-coord inbox", "draft from user")) == "other"


def test_claude_prompt_requires_visible_idle_composer():
    assert doorbell.claude_composer("│ ❯ \x1b[2mTry a question\x1b[0m │") == "empty"
    assert doorbell.claude_composer("│ ❯ user draft │") == "other"
    assert doorbell.claude_composer("worker output only") is None


def test_tell_files_without_ringing_then_uses_own_path(tmp_path):
    plan, d = setup(tmp_path)
    coord = Coord()
    w, sent = world(coord)
    engine.tell(plan, d, w, "a", "check the review")
    assert coord.sent == [("check the review", True, True)]
    assert sent == [("%9", " >>> session-coord inbox"), ("%9", None)]


def test_unrung_mail_does_not_suppress_next_tell(tmp_path):
    plan, d = setup(tmp_path)
    coord = Coord()
    w, sent = world(coord, capture=FIXTURE.read_text())
    engine.tell(plan, d, w, "a", "first")
    engine.tell(plan, d, w, "a", "second")
    assert len(coord.sent) == 2
    assert sent == [("%9", None)]  # the existing exact doorbell is submitted once


def test_prior_rung_unread_batch_suppresses_an_extra_ring(tmp_path):
    plan, d = setup(tmp_path)
    coord = Coord()
    w, sent = world(coord)
    with store.transaction(d) as doc:
        doc["workers"]["w"]["doorbell"] = {"state": "submitted", "pane": "%9",
                                                "session": "sid", "repo": "/r",
                                                "rung_ids": ["m1"], "attempts": []}
    engine.tell(plan, d, w, "a", "another detail")
    assert sent == []


def test_cap_waits_then_rings_once_when_window_opens_if_still_unread(tmp_path):
    plan, d = setup(tmp_path)
    coord = Coord()
    w, sent = world(coord)
    with store.transaction(d) as doc:
        doc["workers"]["w"]["doorbell"] = {"attempts": [(NOW - dt.timedelta(minutes=30)).isoformat()] * 3}
    engine.tell(plan, d, w, "a", "need review")
    assert sent == []
    w.now = lambda: NOW + dt.timedelta(minutes=31)
    engine.doorbell_pass(plan, d, w)
    assert sent == [("%9", " >>> session-coord inbox"), ("%9", None)]
    engine.doorbell_pass(plan, d, w)
    assert len(sent) == 2


def test_cap_pending_is_dropped_when_mail_has_been_read(tmp_path):
    plan, d = setup(tmp_path)
    coord = Coord()
    w, sent = world(coord)
    with store.transaction(d) as doc:
        doc["workers"]["w"]["doorbell"] = {"state": "queued", "pane": "%9",
                                                "session": "sid", "repo": "/r", "attempts": []}
    coord.ids.clear()
    engine.doorbell_pass(plan, d, w)
    assert sent == []
    assert "state" not in store.read(d)["workers"]["w"]["doorbell"]


def test_review_with_unread_mail_records_idle_wait_start(tmp_path):
    plan, d = setup(tmp_path)
    coord = Coord()
    w, _ = world(coord)
    engine.doorbell_pass(plan, d, w)
    assert store.read(d)["items"]["a"]["review_unread_since"] == NOW.isoformat()


def test_review_codex_worker_with_only_a_pane_resolves_its_inbox(tmp_path):
    plan, d = setup(tmp_path)
    coord = Coord()
    w, _ = world(coord)
    with store.transaction(d) as doc:
        doc["items"]["a"]["session"] = ""
        doc["workers"]["w"]["session"] = ""
    engine.doorbell_pass(plan, d, w)
    assert store.read(d)["items"]["a"]["review_unread_since"] == NOW.isoformat()


def test_next_watch_pass_submits_exact_pending_once(tmp_path):
    plan, d = setup(tmp_path)
    coord = Coord()
    w, sent = world(coord, capture=FIXTURE.read_text())
    with store.transaction(d) as doc:
        doc["workers"]["w"]["doorbell"] = {"state": "unconfirmed", "pane": "%9",
                                                "session": "sid", "repo": "/r", "attempts": []}
    engine.doorbell_pass(plan, d, w)
    engine.doorbell_pass(plan, d, w)
    assert sent == [("%9", None)]
    assert store.read(d)["workers"]["w"]["doorbell"]["state"] == "submitted"


def test_changed_composer_raises_pane_attention_without_submitting(tmp_path):
    plan, d = setup(tmp_path)
    coord = Coord()
    w, sent = world(coord, capture="› draft from user")
    with store.transaction(d) as doc:
        doc["workers"]["w"]["doorbell"] = {"state": "unconfirmed", "pane": "%9",
                                                "session": "sid", "repo": "/r", "attempts": []}
    engine.doorbell_pass(plan, d, w)
    assert sent == []
    assert "%9" in store.read(d)["workers"]["w"]["doorbell"]["attention"]
    assert any("pane %9" in line for line in render.summary(
        plan, store.read(d), Config(), NOW)["attention"])
