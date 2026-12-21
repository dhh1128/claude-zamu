"""The sender owns an actual ring, rather than treating filed mail as one."""

from __future__ import annotations

import datetime as dt
from pathlib import Path

from zamu import doorbell, engine, render, store
from zamu.config import Config
from zamu.plan import parse

NOW = dt.datetime(2026, 12, 6, 12, tzinfo=dt.timezone.utc)
FIXTURE = Path(__file__).parent / "fixtures" / "codex_doorbell_pending.txt"
IDLE_FIXTURE = Path(__file__).parent / "fixtures" / "codex_idle_pane.txt"
WORKING_FIXTURE = Path(__file__).parent / "fixtures" / "codex_working_pane.txt"
WAITING_FIXTURE = Path(__file__).parent / "fixtures" / "codex_waiting_terminal_pane.txt"
DONE_FIXTURE = Path(__file__).parent / "fixtures" / "codex_completed_turn_pane.txt"
CLAUDE_SUGGESTION_FIXTURE = Path(__file__).parent / "fixtures" / "quiet_pane.txt"
CLAUDE_TYPED_FIXTURE = Path(__file__).parent / "fixtures" / "claude_typed_draft_pane.txt"


def captured(path: Path) -> str:
    """Restore the ANSI bytes escaped so GitHub can display the pane captures."""
    return path.read_text().replace(r"\x1b", "\x1b")


class Coord:
    def __init__(self):
        self.ids = {"m1"}
        self.sent = []

    def board(self, repo):
        return [{"session_id": "sid", "pane": "%9", "engine": "codex"}]

    def live_sessions(self, repo):
        return {"sid"}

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


def test_real_idle_codex_pane_has_an_empty_composer():
    assert doorbell.composer(captured(IDLE_FIXTURE)) == "empty"
    assert doorbell.composer(captured(DONE_FIXTURE)) == "empty"


def test_codex_working_indicator_makes_empty_composer_busy():
    assert doorbell.composer("• Working (2m 11s • esc to interrupt)\n"
                             "› Ask Codex to do anything\n") == "working"
    assert doorbell.composer(captured(WORKING_FIXTURE)) == "working"
    assert doorbell.composer(captured(WAITING_FIXTURE)) == "working"
    assert doorbell.composer("• Working (2m 11s • esc to interrupt)\n"
                             "  ⠋ generating\n"
                             "› Ask Codex to do anything\n") == "working"
    assert doorbell.composer("• Waiting for background terminal (2m • esc to interrupt)\n"
                             "  └ task details\n"
                             "› Ask Codex to do anything\n") == "working"
    assert doorbell.composer("⠋ generating\n› Ask Codex to do anything\n") == "working"
    assert doorbell.composer("• Ran task\n  └ ⠋ generating\n"
                             "› Ask Codex to do anything\n") == "working"
    assert doorbell.composer("• Working (2m • esc to interrupt)\n"
                             "• Ran command\n› Ask Codex to do anything\n") == "working"
    assert doorbell.composer("• Ran old command\n  ⠋ old progress\n"
                             "• Ran new command\n"
                             "› Ask Codex to do anything\n") == "empty"
    assert doorbell.composer("  Waiting for approval\n"
                             "› Ask Codex to do anything\n") == "working"
    assert doorbell.composer("• Ran command\n  ordinary output\n"
                             "› Ask Codex to do anything\n") == "empty"
    assert doorbell.composer("~/project\n  ordinary output\n"
                             "› Ask Codex to do anything\n") == "empty"
    assert doorbell.composer("Worked for 1m 2s\n  final detail\n"
                             "› Ask Codex to do anything\n") == "empty"
    assert doorbell.composer("• New status\n› Ask Codex to do anything\n") == "working"
    assert doorbell.composer((Path(__file__).parent / "fixtures" /
                             "codex_wrapped_run_pane.txt").read_text()) == "empty"
    assert doorbell.composer("›\n") is None


def test_claude_prompt_requires_visible_idle_composer():
    assert doorbell.claude_composer("│ ❯ \x1b[2mTry a question\x1b[0m │") == "empty"
    assert doorbell.claude_composer(captured(CLAUDE_SUGGESTION_FIXTURE)) == "empty"
    assert doorbell.claude_composer("❯ \x1b[2mok\x1b[0m") == "empty"
    assert doorbell.claude_composer("❯ \x1b[2m>>> session-coord inbox\x1b[0m") == "empty"
    assert doorbell.claude_composer("❯ user draft \x1b[2mTry more\x1b[0m") == "other"
    assert doorbell.claude_composer("❯ >>> session-coord inbox \x1b[2mTry more\x1b[0m") == "exact"
    assert doorbell.claude_composer(captured(CLAUDE_TYPED_FIXTURE)) == "other"
    assert doorbell.claude_composer("│ ❯ user draft │") == "other"
    assert doorbell.claude_composer("worker output only") is None


def test_claude_idle_suggestion_rings_but_typed_draft_does_not(tmp_path):
    plan, d = setup(tmp_path)
    with store.transaction(d) as doc:
        doc["items"]["a"]["engine"] = "claude"
        doc["workers"]["w"]["engine"] = "claude"
    coord = Coord()
    coord.board = lambda repo: [{"session_id": "sid", "pane": "%9", "engine": "claude"}]
    w, sent = world(coord, capture=captured(CLAUDE_SUGGESTION_FIXTURE))
    engine.tell(plan, d, w, "a", "read the update")
    assert sent == [("%9", doorbell.DOORBELL), ("%9", None)]
    assert store.read(d)["workers"]["w"]["doorbell"]["state"] == "submitted"

    coord.ids.clear()
    sent.clear()
    w.pane_capture = lambda pane: captured(CLAUDE_TYPED_FIXTURE)
    engine.tell(plan, d, w, "a", "another update")
    assert sent == []
    assert store.read(d)["workers"]["w"]["doorbell"]["state"] == "queued"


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


def test_successful_codex_submit_confirms_ring_and_suppresses_next_tell(tmp_path):
    plan, d = setup(tmp_path)
    coord = Coord()
    w, sent = world(coord)
    engine.tell(plan, d, w, "a", "first")
    assert sent == [("%9", " >>> session-coord inbox"), ("%9", None)]
    engine.doorbell_pass(plan, d, w)  # the composer has cleared, but mail is still unread
    bell = store.read(d)["workers"]["w"]["doorbell"]
    assert bell["state"] == "submitted"
    assert bell["rung_ids"] == ["m1"]
    assert "attention" not in bell
    engine.tell(plan, d, w, "a", "second")
    assert len(sent) == 2
    assert "attention" not in store.read(d)["workers"]["w"]["doorbell"]


def test_second_tell_before_watch_confirms_empty_composer_without_extra_ring(tmp_path):
    plan, d = setup(tmp_path)
    coord = Coord()
    w, sent = world(coord)
    engine.tell(plan, d, w, "a", "first")
    engine.tell(plan, d, w, "a", "second")
    assert len(sent) == 2
    bell = store.read(d)["workers"]["w"]["doorbell"]
    assert bell["state"] == "submitted" and "attention" not in bell


def test_empty_composer_does_not_confirm_a_failed_send(tmp_path):
    plan, d = setup(tmp_path)
    coord = Coord()
    w, _ = world(coord)
    w.pane_send = lambda pane, text: False
    engine.tell(plan, d, w, "a", "first")
    engine.doorbell_pass(plan, d, w)
    bell = store.read(d)["workers"]["w"]["doorbell"]
    assert bell["state"] == "unconfirmed"
    assert "send failed" in bell["attention"]
    assert "rung_ids" not in bell


def test_empty_composer_after_crash_before_enter_stays_unconfirmed(tmp_path):
    plan, d = setup(tmp_path)
    coord = Coord()
    w, _ = world(coord)
    with store.transaction(d) as doc:
        doc["workers"]["w"]["doorbell"] = {"state": "unconfirmed", "pane": "%9",
                                                "session": "sid", "repo": "/r",
                                                "batch_ids": ["m1"], "enter_sent": False}
    engine.doorbell_pass(plan, d, w)
    bell = store.read(d)["workers"]["w"]["doorbell"]
    assert bell["state"] == "unconfirmed" and "rung_ids" not in bell
    assert "%9" in bell["attention"]


def test_busy_codex_capture_does_not_create_false_changed_composer_attention(tmp_path):
    plan, d = setup(tmp_path)
    coord = Coord()
    w, _ = world(coord)
    engine.tell(plan, d, w, "a", "first")
    w.pane_capture = lambda p: None
    engine.doorbell_pass(plan, d, w)
    bell = store.read(d)["workers"]["w"]["doorbell"]
    assert bell["state"] == "unconfirmed"
    assert "attention" not in bell


def test_idle_tell_rings_even_after_three_recent_ring_attempts(tmp_path):
    plan, d = setup(tmp_path)
    coord = Coord()
    w, sent = world(coord)
    with store.transaction(d) as doc:
        doc["workers"]["w"]["doorbell"] = {"attempts": [(NOW - dt.timedelta(minutes=30)).isoformat()] * 3}
    assert engine.tell(plan, d, w, "a", "need review").endswith("doorbell sent, verifying")
    assert sent == [("%9", " >>> session-coord inbox"), ("%9", None)]
    assert len(store.read(d)["workers"]["w"]["doorbell"]["attempts"]) == 4


def test_safety_ceiling_raises_attention_for_a_new_batch(tmp_path):
    plan, d = setup(tmp_path)
    coord = Coord()
    w, sent = world(coord)
    with store.transaction(d) as doc:
        doc["workers"]["w"]["doorbell"] = {
            "attempts": [(NOW - dt.timedelta(minutes=30)).isoformat()] * 10}
    assert engine.tell(plan, d, w, "a", "need review").endswith("doorbell needs attention")
    assert sent == []
    bell = store.read(d)["workers"]["w"]["doorbell"]
    assert bell["state"] == "queued"
    assert "10 rings" in bell["attention"] and "%9" in bell["attention"]
    w.pane_capture = lambda p: "› draft from user"
    engine.doorbell_pass(plan, d, w)
    assert "10 rings" in store.read(d)["workers"]["w"]["doorbell"]["attention"]
    w.pane_capture = lambda p: "› Ask Codex to do anything"
    w.now = lambda: NOW + dt.timedelta(minutes=31)
    engine.doorbell_pass(plan, d, w)
    assert sent == [("%9", " >>> session-coord inbox"), ("%9", None)]
    assert "attention" not in store.read(d)["workers"]["w"]["doorbell"]


def test_safety_ceiling_alert_survives_failed_later_ring(tmp_path):
    plan, d = setup(tmp_path)
    w, _ = world(Coord())
    with store.transaction(d) as doc:
        doc["workers"]["w"]["doorbell"] = {
            "attempts": [(NOW - dt.timedelta(minutes=30)).isoformat()] * 10}
    engine.tell(plan, d, w, "a", "need review")
    w.now = lambda: NOW + dt.timedelta(minutes=31)
    w.pane_send = lambda pane, text: False
    engine.doorbell_pass(plan, d, w)
    w.pane_capture = lambda pane: "› draft from user"
    engine.doorbell_pass(plan, d, w)
    assert "10 rings" in store.read(d)["workers"]["w"]["doorbell"]["attention"]


def test_pulse_rings_deferred_mail_before_parking(tmp_path, monkeypatch):
    plan, d = setup(tmp_path)
    coord = Coord()
    w, sent = world(coord, capture="• Working (2m • esc to interrupt)\n"
                                   "  ⠋ generating\n› Ask Codex to do anything\n")
    assert engine.tell(plan, d, w, "a", "need review").endswith("doorbell pending")
    w.pane_capture = lambda p: captured(IDLE_FIXTURE)
    parked_after_ring = []

    def park_due(*args, **kwargs):
        parked_after_ring.append(list(sent))
        return []

    monkeypatch.setattr(engine, "park_due", park_due)
    engine.pulse(plan, d, Config(), w, oracles_due=False)
    assert sent == [("%9", " >>> session-coord inbox"), ("%9", None)]
    assert parked_after_ring == [list(sent)]


def test_working_tell_rings_on_first_idle_watch_pass(tmp_path):
    plan, d = setup(tmp_path)
    coord = Coord()
    w, sent = world(coord, capture="• Working (2m 11s • esc to interrupt)\n"
                                   "› Ask Codex to do anything\n")
    assert engine.tell(plan, d, w, "a", "need review").endswith("doorbell pending")
    assert sent == []
    assert "attention" not in store.read(d)["workers"]["w"]["doorbell"]
    w.pane_capture = lambda p: captured(IDLE_FIXTURE)
    engine.doorbell_pass(plan, d, w)
    assert sent == [("%9", " >>> session-coord inbox"), ("%9", None)]


def test_draft_tell_rings_on_first_empty_watch_pass(tmp_path):
    plan, d = setup(tmp_path)
    coord = Coord()
    w, sent = world(coord, capture="› draft from user")
    assert engine.tell(plan, d, w, "a", "need review").endswith("doorbell pending")
    assert sent == []
    w.pane_capture = lambda p: "› Ask Codex to do anything"
    engine.doorbell_pass(plan, d, w)
    assert sent == [("%9", " >>> session-coord inbox"), ("%9", None)]


def test_working_deferral_raises_pane_attention_after_ten_minutes(tmp_path):
    plan, d = setup(tmp_path)
    coord = Coord()
    w, sent = world(coord, capture="• Unrecognised status\n› Ask Codex to do anything")
    assert engine.tell(plan, d, w, "a", "need review").endswith("doorbell pending")
    assert store.read(d)["workers"]["w"]["doorbell"]["working_since"] == NOW.isoformat()
    w.now = lambda: NOW + dt.timedelta(minutes=9)
    assert engine.tell(plan, d, w, "a", "another detail").endswith("doorbell pending")
    assert store.read(d)["workers"]["w"]["doorbell"]["working_since"] == NOW.isoformat()
    w.now = lambda: NOW + dt.timedelta(minutes=11)
    engine.doorbell_pass(plan, d, w)
    bell = store.read(d)["workers"]["w"]["doorbell"]
    assert bell["state"] == "queued"
    assert "%9" in bell["attention"] and "Unrecognised status" in bell["attention"]
    assert sent == []
    w.pane_capture = lambda p: captured(IDLE_FIXTURE)
    engine.doorbell_pass(plan, d, w)
    bell = store.read(d)["workers"]["w"]["doorbell"]
    assert "working_since" not in bell and "attention" not in bell
    assert sent == [("%9", " >>> session-coord inbox"), ("%9", None)]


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


def test_item_only_review_worker_counts_unread_mail(tmp_path):
    plan, d = setup(tmp_path)
    coord = Coord()
    w, _ = world(coord)
    with store.transaction(d) as doc:
        doc.pop("workers")
    engine.doorbell_pass(plan, d, w)
    assert store.read(d)["items"]["a"]["review_unread_since"] == NOW.isoformat()
    assert engine.wait_rounds(plan, d, engine.World(now=lambda: NOW + dt.timedelta(minutes=31),
                                                    pane_capture=lambda p: FIXTURE.read_text()))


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


def test_next_unread_batch_can_retry_after_prior_batch_was_read(tmp_path):
    plan, d = setup(tmp_path)
    coord = Coord()
    w, sent = world(coord, capture=FIXTURE.read_text())
    engine.tell(plan, d, w, "a", "first")
    assert sent == [("%9", None)]
    coord.ids.clear()
    engine.doorbell_pass(plan, d, w)
    bell = store.read(d)["workers"]["w"]["doorbell"]
    assert "submit_retried" not in bell and "state" not in bell
    w.pane_capture = lambda p: "› Ask Codex to do anything"
    engine.tell(plan, d, w, "a", "second")
    assert sent[-2:] == [("%9", " >>> session-coord inbox"), ("%9", None)]


def test_new_batch_rings_even_without_an_empty_inbox_watch_pass(tmp_path):
    plan, d = setup(tmp_path)
    coord = Coord()
    w, sent = world(coord, capture=FIXTURE.read_text())
    engine.tell(plan, d, w, "a", "first")
    coord.ids.clear()  # the recipient drained the first batch between watch passes
    w.pane_capture = lambda p: "› Ask Codex to do anything"
    engine.tell(plan, d, w, "a", "second")
    assert sent[-2:] == [("%9", " >>> session-coord inbox"), ("%9", None)]


def test_failed_tell_inbox_read_still_queues_new_batch(tmp_path):
    plan, d = setup(tmp_path)

    class FlakyCoord(Coord):
        reads = 0

        def unread_ids(self, repo, session):
            self.reads += 1
            return None if self.reads == 1 else set(self.ids)

    coord = FlakyCoord()
    coord.sent = [("prior", True, True)]
    coord.ids = {"m2"}  # m1 was read after the prior exact-composer retry
    w, sent = world(coord)
    with store.transaction(d) as doc:
        doc["workers"]["w"]["doorbell"] = {
            "state": "submitted", "pane": "%9", "session": "sid", "repo": "/r",
            "submit_retried": NOW.isoformat(), "batch_ids": ["m1"], "rung_ids": ["m1"]}
    engine.tell(plan, d, w, "a", "new batch")
    assert sent == [("%9", " >>> session-coord inbox"), ("%9", None)]
    assert store.read(d)["workers"]["w"]["doorbell"]["batch_ids"] == ["m2"]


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
