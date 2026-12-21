"""Wait rounds: a waiting or quiet worker is PM news within the hour, not after nag_after."""

from __future__ import annotations

import datetime as dt
import json
from pathlib import Path

import pytest

from zamu import engine, friction, graph, pane, portfolio, render, store, watch
from zamu.config import Config
from zamu.plan import PlanError, parse
from zamu.procs import Proc

T0 = dt.datetime(2026, 12, 1, 12, tzinfo=dt.timezone.utc)
CAPTURE = ("some earlier output\n\n"
           "● Should the cap be 14d or the item's nag_after?\n"
           "  I need a one-line answer before I go on.\n\n"
           "╭──────────────────────────────╮\n"
           "│ ❯ \x1b[2mTry \"how does pane.py work?\"\x1b[0m │\n"
           "╰──────────────────────────────╯\n")


def setup(tmp_path, *, meta="", item_extra="", rec=None):
    repo = tmp_path / "repo"
    tree = repo / ".worktrees" / "a"
    tree.mkdir(parents=True)
    plan = parse(f'[plan]\n{meta}\n[items.a]\ntitle="A"\nkind="build"\nrepo="{repo}"\n'
                 f'oracle="manual"\n{item_extra}\n', tmp_path / "plan.toml")
    base = {"state": "running", "engine": "claude", "session": "sid", "token": "sid",
            "pane": "%1", "ours": True, "wid": "a", "worker": "live", "worktree": str(tree),
            "last_report": engine._iso(T0), "last_line": "need an answer"}
    base.update(rec or {})
    with store.transaction(tmp_path) as doc:
        doc["items"]["a"] = base
    return plan, tree


def world(t, capture=CAPTURE, calls=None):
    return engine.World(now=lambda: t, pane_capture=lambda _p: capture,
                        run=lambda argv: (calls.append(list(argv)) if calls is not None else None)
                        or (0, "", ""))


def at(minutes):
    return T0 + dt.timedelta(minutes=minutes)


# --- the plan key -------------------------------------------------------------------------

def test_wait_rounds_minutes_defaults_to_thirty_and_refuses_negative(tmp_path):
    plan, _ = setup(tmp_path)
    assert plan.wait_rounds_minutes == 30
    assert setup(tmp_path / "z", meta="wait_rounds_minutes = 0")[0].wait_rounds_minutes == 0
    with pytest.raises(PlanError, match="wait_rounds_minutes"):
        setup(tmp_path / "n", meta="wait_rounds_minutes = -1")


# --- the pane tail ------------------------------------------------------------------------

def test_tail_strips_ansi_blank_lines_and_dim_suggestion():
    lines = pane.tail(CAPTURE)
    assert "● Should the cap be 14d or the item's nag_after?" in lines
    assert all("\x1b" not in line for line in lines)
    assert all(line.strip() for line in lines)
    assert not any("Try" in line for line in lines)


def test_tail_keeps_typed_input_and_last_fifteen_lines():
    capture = "\n".join(f"line {i}" for i in range(40)) + "\n│ ❯ plain typed words │\n"
    lines = pane.tail(capture)
    assert len(lines) == 15
    assert lines[-1].endswith("❯ plain typed words │")
    assert lines[0] == "line 26"


# --- when a round fires -------------------------------------------------------------------

def test_waiting_round_fires_after_threshold_not_before(tmp_path):
    plan, _ = setup(tmp_path, rec={"waiting": "which cap? Q-ABCD"})
    assert engine.wait_rounds(plan, tmp_path, world(at(29))) == []
    (block,) = engine.wait_rounds(plan, tmp_path, world(at(31)))
    head, *tail = block.splitlines()
    assert head.startswith("a: waiting 31m")
    assert '"which cap? Q-ABCD"' in head
    assert any("Should the cap be 14d" in line for line in tail)
    assert not any("Try" in line for line in tail)
    events = [e for e in store.events(tmp_path) if e["what"] == "wait_round"]
    assert len(events) == 1 and events[0]["state"] == "waiting"


def test_stuck_fires_like_waiting(tmp_path):
    plan, _ = setup(tmp_path, rec={"stuck": "no push access"})
    (block,) = engine.wait_rounds(plan, tmp_path, world(at(45)))
    assert block.startswith("a: stuck 45m")


def test_one_round_per_worker_then_doubling_backoff(tmp_path):
    plan, _ = setup(tmp_path, rec={"waiting": "which cap?"})
    fired = [m for m in range(0, 400, 1) if engine.wait_rounds(plan, tmp_path, world(at(m)))]
    # 30, then 60 later, then 120 later
    assert fired == [30, 90, 210]


def test_backoff_is_capped_at_nag_after(tmp_path):
    plan, _ = setup(tmp_path, item_extra='nag_after = "1h"', rec={"waiting": "which cap?"})
    fired = [m for m in range(0, 300, 1) if engine.wait_rounds(plan, tmp_path, world(at(m)))]
    assert fired == [30, 90, 150, 210, 270]


def test_fresh_report_resets_the_round(tmp_path):
    plan, _ = setup(tmp_path, rec={"waiting": "which cap?"})
    assert engine.wait_rounds(plan, tmp_path, world(at(31)))
    engine.report(plan, tmp_path, world(at(40)), "a", "waiting", "a different question")
    assert engine.wait_rounds(plan, tmp_path, world(at(60))) == []
    (block,) = engine.wait_rounds(plan, tmp_path, world(at(70)))
    assert "a different question" in block
    engine.report(plan, tmp_path, world(at(75)), "a", "running", "answered, going on")
    assert engine.wait_rounds(plan, tmp_path, world(at(300))) == []
    assert "round" not in store.read(tmp_path)["items"]["a"]


def test_zero_disables_rounds(tmp_path):
    plan, _ = setup(tmp_path, meta="wait_rounds_minutes = 0", rec={"waiting": "which cap?"})
    assert engine.wait_rounds(plan, tmp_path, world(at(600))) == []


def test_finished_item_has_no_round(tmp_path):
    plan, _ = setup(tmp_path, rec={"waiting": "which cap?", "state": "done"})
    assert engine.wait_rounds(plan, tmp_path, world(at(600))) == []


# --- quiet panes --------------------------------------------------------------------------

def quiet_rec(cpu_procs):
    return {"pane_activity": T0.timestamp(), "pane_quote": "Shall I go ahead?",
            "park_sample": {"cpu": {str(i): 1 for i in range(cpu_procs)},
                            "since": engine._iso(T0), "last_report": engine._iso(T0)}}


def test_quiet_pane_with_idle_tree_fires(tmp_path):
    plan, _ = setup(tmp_path, rec=quiet_rec(2))
    assert engine.wait_rounds(plan, tmp_path, world(at(29))) == []
    (block,) = engine.wait_rounds(plan, tmp_path, world(at(31)))
    assert block.startswith("a: quiet 31m")
    assert '"Shall I go ahead?"' in block


def test_quiet_pane_with_busy_tree_does_not_fire(tmp_path):
    plan, _ = setup(tmp_path, rec=quiet_rec(3))
    assert engine.wait_rounds(plan, tmp_path, world(at(120))) == []


def test_quiet_pane_without_a_process_sample_does_not_fire(tmp_path):
    rec = quiet_rec(2)
    rec.pop("park_sample")
    plan, _ = setup(tmp_path, rec=rec)
    assert engine.wait_rounds(plan, tmp_path, world(at(120))) == []


def test_background_shell_footer_blocks_quiet_round_and_parking(tmp_path):
    capture = (Path(__file__).parent / "fixtures" / "claude_background_shell_pane.txt").read_text()
    plan, _ = setup(tmp_path, rec=quiet_rec(2))
    with store.transaction(tmp_path) as doc:
        engine._quiet_panes(plan, doc, graph.states(plan, doc),
                            engine.World(pane_activity=lambda _p: T0.timestamp(),
                                         pane_capture=lambda _p: capture),
                            Config(), at(31))
    assert not any("pane quiet" in line for line in
                   render.summary(plan, store.read(tmp_path), Config(), at(31))["attention"])
    assert engine.wait_rounds(plan, tmp_path, world(at(31), capture=capture)) == []
    calls = []
    engine.park_due(plan, tmp_path, Config(park_after_minutes=30),
                    park_world(at(31), calls, capture=capture))
    assert graph.states(plan, store.read(tmp_path))["a"] == "running"
    assert not any(argv[:2] == ["tmux", "kill-window"] for argv in calls)


def test_fresh_capture_blocks_quiet_round_without_a_pane_prepass(tmp_path):
    capture = (Path(__file__).parent / "fixtures" / "claude_background_shell_pane.txt").read_text()
    plan, _ = setup(tmp_path, rec=quiet_rec(2))
    assert engine.wait_rounds(plan, tmp_path, world(at(31), capture=capture)) == []
    assert not [e for e in store.events(tmp_path) if e["what"] == "wait_round"]


@pytest.mark.parametrize("rec,force", [({"waiting": "shell still running"}, False),
                                             ({"state": "review"}, True)])
def test_background_shell_blocks_reported_and_forced_parking(tmp_path, rec, force):
    capture = (Path(__file__).parent / "fixtures" / "claude_background_shell_pane.txt").read_text()
    plan, _ = setup(tmp_path, rec=rec)
    calls = []
    if not force:
        engine.park_due(plan, tmp_path, Config(park_after_minutes=30),
                        park_world(T0, calls, capture=capture))
    engine.park_due(plan, tmp_path, Config(park_after_minutes=30),
                    park_world(T0 if force else at(31), calls, capture=capture),
                    force_review={"a"} if force else None)
    assert graph.states(plan, store.read(tmp_path))["a"] == rec.get("state", "running")
    assert not any(argv[:2] == ["tmux", "kill-window"] for argv in calls)


def test_last_shell_evidence_blocks_park_when_fresh_capture_fails(tmp_path):
    plan, _ = setup(tmp_path, rec={**quiet_rec(2), "pane_shells_running": True})
    calls = []
    with store.transaction(tmp_path) as doc:
        engine._quiet_panes(plan, doc, graph.states(plan, doc),
                            engine.World(pane_activity=lambda _p: T0.timestamp(),
                                         pane_capture=lambda _p: None),
                            Config(), at(31))
    assert store.read(tmp_path)["items"]["a"]["pane_shells_running"] is True
    engine.park_due(plan, tmp_path, Config(park_after_minutes=30),
                    park_world(at(31), calls, capture=None))
    assert graph.states(plan, store.read(tmp_path))["a"] == "running"
    assert not any(argv[:2] == ["tmux", "kill-window"] for argv in calls)
    with store.transaction(tmp_path) as doc:
        engine._quiet_panes(plan, doc, graph.states(plan, doc),
                            engine.World(pane_activity=lambda _p: T0.timestamp(),
                                         pane_capture=lambda _p: CAPTURE),
                            Config(), at(32))
    assert store.read(tmp_path)["items"]["a"]["pane_shells_running"] is False


def test_unreadable_pane_still_fires_and_says_so(tmp_path):
    plan, _ = setup(tmp_path, rec={"waiting": "which cap?"})
    (block,) = engine.wait_rounds(plan, tmp_path, world(at(31), capture=None))
    assert "pane: could not capture" in block


# --- parked workers -----------------------------------------------------------------------

def park_world(t, calls, capture=CAPTURE):
    ps = [Proc(1, 0, "/r", 1, 100, "sh"), Proc(2, 1, "/r", 10, 101, "claude --resume sid")]
    return engine.World(now=lambda: t, scan=lambda: ps, pane_pid=lambda _p: 1,
                        pane_has_session=lambda _p, _s: True,
                        pane_activity=lambda _p: T0.timestamp(),
                        pane_capture=lambda _p: capture,
                        merge_locked=lambda _r: False,
                        run=lambda argv: (calls.append(list(argv)), (0, "", ""))[1])


def test_parked_worker_carries_tail_captured_at_park(tmp_path):
    plan, _ = setup(tmp_path, rec={"waiting": "which cap?"})
    calls: list = []
    engine.park_due(plan, tmp_path, Config(park_after_minutes=30), park_world(T0, calls))
    assert engine.park_due(plan, tmp_path, Config(park_after_minutes=30),
                           park_world(at(31), calls))
    rec = store.read(tmp_path)["items"]["a"]
    assert graph.states(plan, store.read(tmp_path))["a"] == "parked"
    assert any("Should the cap be 14d" in line for line in rec["parked"]["tail"])
    # The window is gone now; the round must use the tail kept at park time.
    (block,) = engine.wait_rounds(plan, tmp_path, world(at(32), capture=None))
    assert block.startswith("a: parked, waiting 32m")
    assert "Should the cap be 14d" in block
    assert "could not capture" not in block


def test_quiet_park_keeps_when_the_quiet_began(tmp_path):
    rec = {"pane_quote": "Shall I go ahead?"}
    plan, _ = setup(tmp_path, rec=rec)
    calls: list = []
    engine.park_due(plan, tmp_path, Config(park_after_minutes=30), park_world(T0, calls))
    assert engine.park_due(plan, tmp_path, Config(park_after_minutes=30),
                           park_world(at(31), calls))
    (block,) = engine.wait_rounds(plan, tmp_path, world(at(33), capture=None))
    assert block.startswith("a: parked, quiet 33m")


# --- board, dashboard and the watcher ------------------------------------------------------

def test_board_lists_waits_oldest_first(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    plan = parse("".join(f'[items.{i}]\ntitle="{i}"\nkind="build"\nrepo="{repo}"\noracle="manual"\n'
                         for i in ("b", "c")), tmp_path / "plan.toml")
    with store.transaction(tmp_path) as doc:
        doc["items"]["b"] = {"state": "running", "worker": "live", "waiting": "newer question",
                             "last_report": engine._iso(at(-20))}
        doc["items"]["c"] = {"state": "running", "worker": "live", "stuck": "older problem",
                             "last_report": engine._iso(at(-180))}
    s = render.summary(plan, store.read(tmp_path), Config(), T0)
    assert s["waits"] == ['c stuck 3h: "older problem"', 'b waiting 20m: "newer question"']
    out = render.board(plan, store.read(tmp_path), Config(), T0)
    assert "waits, oldest first:\n  c stuck 3h" in out


def test_dashboard_lists_waiting_workers_oldest_first(tmp_path, monkeypatch):
    monkeypatch.setenv("ZAMU_HOME", str(tmp_path / "home"))
    for name, minutes in (("p1", 20), ("p2", 200)):
        d = tmp_path / "home" / "plans" / name
        d.mkdir(parents=True)
        (d / "plan.toml").write_text(f'[items.a]\ntitle="A"\nkind="build"\nrepo="{tmp_path}"\n'
                                     'oracle="manual"\n')
        with store.transaction(d) as doc:
            doc["items"]["a"] = {"state": "running", "worker": "live",
                                 "waiting": f"question from {name}",
                                 "last_report": engine._iso(at(-minutes))}
    w = engine.World(now=lambda: T0, run=lambda argv: (1, "", ""))
    data = portfolio.snapshot(Config(), w, dashboard=True)
    assert [r["id"] for r in data["worker_waits"]] == ["p2/a", "p1/a"]
    out = portfolio.dashboard(data, None)
    assert "Workers waiting, oldest first:\n  p2/a waiting 3h: question from p2" in out


def test_watch_digest_carries_rounds():
    t = watch.Tick("p", rounds=["a: waiting 31m, last report \"x\"\n    | tail"])
    assert t.news
    assert "rounds:\na: waiting 31m" in t.digest()


# --- friction -----------------------------------------------------------------------------

def test_friction_wait_hours_span_park_and_resume(tmp_path):
    d = tmp_path / "plan"
    d.mkdir()
    rows = [
        {"t": engine._iso(at(0)), "item": "a", "what": "report", "state": "waiting"},
        {"t": engine._iso(at(30)), "item": "a", "what": "park"},
        {"t": engine._iso(at(60)), "item": "a", "what": "report", "state": "waiting"},
        {"t": engine._iso(at(120)), "item": "a", "what": "worker", "worker": "live"},
        {"t": engine._iso(at(180)), "item": "a", "what": "report", "state": "running"},
        # a quiet wait only becomes known at its first round, but began earlier
        {"t": engine._iso(at(300)), "item": "b", "what": "wait_round", "state": "quiet",
         "since": engine._iso(at(240))},
        {"t": engine._iso(at(300)), "item": "b", "what": "report", "state": "review"},
    ]
    (d / "events.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))
    out = friction.totals([d], at(400))
    assert out["this_week"]["wait_hours"] == 4.0
    assert out["this_week"]["waited_items"] == 2
    assert out["this_week"]["wait_hours_per_item"] == 2.0


def test_wait_queued_by_the_pm_has_no_round_but_shows_on_the_board(tmp_path):
    plan, _ = setup(tmp_path, rec={"waiting": "queued to land after x",
                                   "wait_target": {"kind": "pm", "value": "pm"}})
    assert engine.wait_rounds(plan, tmp_path, world(at(600))) == []
    assert render.summary(plan, store.read(tmp_path), Config(), at(600))["waits"] == [
        'a waiting 10h: "queued to land after x"']


def test_wait_on_open_ask_has_no_round_until_the_ask_closes(tmp_path):
    plan, _ = setup(tmp_path, rec={"waiting": "Daniel must decide A-NHA1",
                                   "wait_target": {"kind": "ask", "value": "A-NHA1",
                                                   "observed_open": True}})

    class AskCoord:
        opened = {"A-NHA1"}

        def open_asks(self, _repo):
            return self.opened

    coord = AskCoord()
    w = world(at(600))
    w.coord = coord
    assert engine.wait_rounds(plan, tmp_path, w) == []
    assert "round" not in store.read(tmp_path)["items"]["a"]
    assert render.summary(plan, store.read(tmp_path), Config(), at(600))["waits"] == [
        'a waiting 10h: "Daniel must decide A-NHA1"']

    coord.opened = set()
    assert engine.wait_rounds(plan, tmp_path, w)[0].startswith("a: waiting 10h")


def test_unreadable_ask_queue_does_not_silence_a_wait_round(tmp_path):
    plan, _ = setup(tmp_path, rec={"waiting": "ask A-NHA1",
                                   "wait_target": {"kind": "ask", "value": "A-NHA1",
                                                   "observed_open": True}})
    w = world(at(31))
    w.coord = type("AskCoord", (), {"open_asks": lambda self, repo: None})()
    assert engine.wait_rounds(plan, tmp_path, w)[0].startswith("a: waiting 31m")


# --- review round 1 (glm) -----------------------------------------------------------------

def test_waiting_worker_with_no_pane_gets_a_round_without_a_capture(tmp_path):
    plan, _ = setup(tmp_path, rec={"waiting": "which cap?", "pane": ""})
    with store.transaction(tmp_path) as doc:
        doc["items"]["a"].pop("pane")
    seen = []
    w = world(at(31))
    w.pane_capture = lambda p: seen.append(p) or CAPTURE
    (block,) = engine.wait_rounds(plan, tmp_path, w)
    assert seen == []
    assert "pane: could not capture" in block


def test_cli_pane_capture_without_a_pane_could_not_look(monkeypatch):
    from zamu import cli
    monkeypatch.setattr(cli.subprocess, "run", lambda *a, **k: pytest.fail("ran tmux"))
    assert cli._pane_capture(None) is None
    assert cli._pane_capture("") is None


def test_digest_with_only_rounds_is_well_formed():
    t = watch.Tick("p", rounds=["a: waiting 31m, \"x\""])
    assert t.digest().startswith("zamu watch, plan p: Run `zamu board --plan p`.\nrounds:\n")
    t = watch.Tick("p", changes=["b done"])
    assert t.digest() == "zamu watch, plan p: b done. Run `zamu board --plan p`."


@pytest.mark.parametrize("opener", ["\x1b[2m", "\x1b[2;3m", "\x1b[1;2m", "\x1b[0;2;37m"])
def test_tail_drops_compound_faint_suggestion(opener):
    capture = f"question?\n│ ❯ {opener}Try \x1b[3m\"how does x work?\"\x1b[23m\x1b[0m │\n"
    assert pane.tail(capture) == ["question?"]


def test_bold_and_normal_reset_are_not_mistaken_for_faint():
    assert pane.tail("│ ❯ \x1b[22mtyped\x1b[0m │\n") == ["│ ❯ typed │"]
    assert pane.tail("│ ❯ \x1b[12mtyped\x1b[0m │\n") == ["│ ❯ typed │"]


def test_quiet_quote_from_an_escaped_capture_reaches_the_round_escape_free(tmp_path):
    plan, _ = setup(tmp_path, rec=quiet_rec(2))
    capture = "\x1b[1m● \x1b[38;5;2mShall I go ahead?\x1b[0m\n│ ❯ \x1b[2mTry it\x1b[0m │\n"
    with store.transaction(tmp_path) as doc:
        doc["items"]["a"].pop("pane_quote")
        engine._quiet_panes(plan, doc, graph.states(plan, doc),
                            engine.World(pane_activity=lambda _p: T0.timestamp(),
                                         pane_capture=lambda _p: capture),
                            Config(), at(31))
    assert store.read(tmp_path)["items"]["a"]["pane_quote"] == "● Shall I go ahead?"
    (block,) = engine.wait_rounds(plan, tmp_path, world(at(31), capture=capture))
    assert "\x1b" not in block and '"● Shall I go ahead?"' in block and "Try" not in block


def test_report_landing_mid_tick_is_not_answered_with_a_stale_round(tmp_path):
    plan, _ = setup(tmp_path, rec={"waiting": "which cap?"})
    w = world(at(31))

    def capture(_p):  # the worker reports while the pane is being read, outside the lock
        engine.report(plan, tmp_path, world(at(31)), "a", "running", "answered, going on")
        return CAPTURE
    w.pane_capture = capture
    assert engine.wait_rounds(plan, tmp_path, w) == []
    assert "round" not in store.read(tmp_path)["items"]["a"]
    assert not [e for e in store.events(tmp_path) if e["what"] == "wait_round"]


def test_backoff_continues_across_a_park(tmp_path):
    plan, _ = setup(tmp_path, rec={"waiting": "which cap?"})
    assert engine.wait_rounds(plan, tmp_path, world(at(30)))
    calls: list = []
    engine.park_due(plan, tmp_path, Config(park_after_minutes=30), park_world(at(30), calls))
    assert engine.park_due(plan, tmp_path, Config(park_after_minutes=30),
                           park_world(at(61), calls))
    assert graph.states(plan, store.read(tmp_path))["a"] == "parked"
    assert engine.wait_rounds(plan, tmp_path, world(at(80), capture=None)) == []
    (block,) = engine.wait_rounds(plan, tmp_path, world(at(90), capture=None))
    assert block.startswith("a: parked, waiting 90m")
    assert store.read(tmp_path)["items"]["a"]["round"]["count"] == 2


def test_two_due_workers_share_one_wake(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    plan = parse("".join(f'[items.{i}]\ntitle="{i}"\nkind="build"\nrepo="{repo}"\noracle="manual"\n'
                         for i in ("b", "c")), tmp_path / "plan.toml")
    with store.transaction(tmp_path) as doc:
        for i, line in (("b", "first question"), ("c", "second question")):
            doc["items"][i] = {"state": "running", "worker": "live", "pane": f"%{i}",
                               "waiting": line, "last_report": engine._iso(T0)}
    blocks = engine.wait_rounds(plan, tmp_path, world(at(31)))
    assert [b.split(":")[0] for b in blocks] == ["b", "c"]
    t = watch.Tick("p", rounds=blocks)
    assert t.digest().count("\n    | ") == 2 * len(pane.tail(CAPTURE))


def test_watch_tick_carries_rounds_to_the_pm(tmp_path, monkeypatch):
    from tests.test_watch import FakeCoord
    monkeypatch.setenv("ZAMU_HOME", str(tmp_path / "home"))
    d = tmp_path / "home" / "plans" / "p"
    d.mkdir(parents=True)
    (d / "plan.toml").write_text(f'[items.a]\ntitle="A"\nkind="build"\nrepo="{tmp_path}"\n'
                                 'oracle="manual"\n')
    with store.transaction(d) as doc:
        doc["items"]["a"] = {"state": "running", "worker": "live", "pane": "%1",
                             "waiting": "which cap?", "last_report": engine._iso(T0)}
        doc["pm"] = {"repo": str(tmp_path), "target": "p-prj"}
    coord = FakeCoord()
    base = lambda: engine.World(coord=coord, now=lambda: at(31),
                                pane_capture=lambda _p: CAPTURE,
                                run=lambda argv: (0, "", ""))
    t = watch.tick(d, Config(), base, oracles_due=False)
    assert len(t.rounds) == 1 and t.rounds[0].startswith("a: waiting 31m")
    (msg,) = coord.msgs
    assert "\nrounds:\na: waiting 31m" in msg[2] and "Should the cap be 14d" in msg[2]
    t = watch.tick(d, Config(), base, oracles_due=False)
    assert t.rounds == [] and len(coord.msgs) == 1


def test_friction_splits_wait_hours_across_the_week_boundary(tmp_path):
    d = tmp_path / "plan"
    d.mkdir()
    monday = dt.datetime(2026, 11, 30, tzinfo=dt.timezone.utc)
    rows = [
        {"t": engine._iso(monday - dt.timedelta(hours=3)), "item": "a", "what": "report",
         "state": "stuck"},
        {"t": engine._iso(monday + dt.timedelta(hours=1)), "item": "a", "what": "report",
         "state": "running"},
    ]
    (d / "events.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))
    out = friction.totals([d], at(0))
    assert out["previous_week"]["wait_hours"] == 3.0
    assert out["this_week"]["wait_hours"] == 1.0
    assert out["previous_week"]["waited_items"] == out["this_week"]["waited_items"] == 1


# --- review round 2 (ds) ------------------------------------------------------------------

def test_parked_quiet_worker_shows_its_pane_quote_not_the_park_reason(tmp_path):
    plan, _ = setup(tmp_path, rec={"pane_quote": "Shall I go ahead?"})
    calls: list = []
    engine.park_due(plan, tmp_path, Config(park_after_minutes=30), park_world(T0, calls))
    assert engine.park_due(plan, tmp_path, Config(park_after_minutes=30),
                           park_world(at(31), calls))
    with store.transaction(tmp_path) as doc:
        doc["items"]["a"].pop("pane_quote", None)  # only the parked record keeps it now
    (block,) = engine.wait_rounds(plan, tmp_path, world(at(33), capture=None))
    assert block.splitlines()[0].startswith('a: parked, quiet 33m, "Shall I go ahead?"')
    assert render.summary(plan, store.read(tmp_path), Config(), at(33))["waits"] == [
        'a parked, quiet 33m: "Shall I go ahead?"']


@pytest.mark.parametrize("colour", ["\x1b[38;5;2m", "\x1b[38;2;2;2;2m", "\x1b[48;5;2m",
                                    "\x1b[1;38;5;2m", "\x1b[38:5:2m"])
def test_colour_arguments_of_two_are_not_faint(colour):
    assert pane.tail(f"│ ❯ {colour}typed words\x1b[0m │\n") == ["│ ❯ typed words │"]


def test_colon_subparameter_is_not_a_faint_attribute():
    assert pane.tail("│ ❯ \x1b[4:2mtyped words\x1b[0m │\n") == ["│ ❯ typed words │"]
    assert pane.tail("│ ❯ \x1b[4:2;2mTry this\x1b[0m │\n") == []


def test_faint_after_a_colour_in_one_sequence_is_still_faint():
    assert pane.tail("ok\n│ ❯ \x1b[38;5;8;2mTry this\x1b[0m │\n") == ["ok"]
    assert pane.tail("│ ❯ typed \x1b[2mTry this\x1b[22m more │\n") == ["│ ❯ typed  more │"]
