"""Wait rounds: a waiting or quiet worker is PM news within the hour, not after nag_after."""

from __future__ import annotations

import datetime as dt
import json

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
