"""A plan's own admit hook decides whether the plan may start or restart a worker now."""

from __future__ import annotations

import datetime as dt
import json
import subprocess

import pytest

from zamu import cli, config, engine, plan_admit, render, store, watch
from zamu.config import Config
from zamu.plan import PlanError, parse

import test_prwatch as tp
import test_watch as tw

T0 = dt.datetime(2026, 10, 12, 12, 0, tzinfo=dt.timezone.utc)


class Probe:
    """The plan's admit command: records each call and answers as told."""

    def __init__(self, rc=0, out="", err="", raises=None):
        self.rc, self.out, self.err, self.raises = rc, out, err, raises
        self.calls = []

    def __call__(self, argv, cwd, timeout, env):
        self.calls.append({"argv": list(argv), "cwd": cwd, "timeout": timeout, "env": env})
        if self.raises:
            raise self.raises
        return self.rc, self.out, self.err


def hold(reason="work hours until 18:00 MST", until=None):
    body = {"reason": reason}
    if until:
        body["until"] = until.isoformat()
    return Probe(75, json.dumps(body))


ADMIT = '[plan]\nadmit = ["~/bin/ko-admit", "--plan-dir", "$ZAMU_PLAN_DIR/x"]\n'
ITEM = '[items.a]\ntitle="A"\nkind="build"\nrepo="/r"\noracle="manual"\n'


# --- the plan file ---------------------------------------------------------------------------

def test_a_plan_without_admit_has_no_hook(tmp_path):
    plan = parse(ITEM, tmp_path / "plan.toml")
    assert plan.admit == () and plan.admit_timeout == 30
    probe = Probe(2)
    w = engine.World(now=lambda: T0, admit_run=probe)
    assert engine.plan_admit(plan, tmp_path, w)["verdict"] == "admit"
    assert probe.calls == [] and "admit" not in store.read(tmp_path)


def test_admit_parses_as_an_argv_with_a_timeout(tmp_path):
    plan = parse(ADMIT + "admit_timeout_seconds = 5\n" + ITEM, tmp_path / "plan.toml")
    assert plan.admit == ("~/bin/ko-admit", "--plan-dir", "$ZAMU_PLAN_DIR/x")
    assert plan.admit_timeout == 5


@pytest.mark.parametrize("bad", ['"ko-admit --now"', "[]", '["ko-admit", 3]', '[""]',
                                 '["ko-admit", ""]'])
def test_check_rejects_a_malformed_admit(tmp_path, bad):
    with pytest.raises(PlanError, match="admit"):
        parse(f"[plan]\nadmit = {bad}\n" + ITEM, tmp_path / "plan.toml")


@pytest.mark.parametrize("bad", ["0", "-1", '"30"', "true"])
def test_check_rejects_a_bad_timeout(tmp_path, bad):
    with pytest.raises(PlanError, match="admit_timeout_seconds"):
        parse(ADMIT + f"admit_timeout_seconds = {bad}\n" + ITEM, tmp_path / "plan.toml")


# --- the contract ----------------------------------------------------------------------------

def setup(tmp_path, extra=""):
    return parse(ADMIT + extra + ITEM, tmp_path / "plan.toml")


def test_exit_zero_admits_and_the_argv_is_expanded_without_a_shell(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    plan = setup(tmp_path, "admit_timeout_seconds = 7\n")
    probe = Probe(0, "")
    got = engine.plan_admit(plan, tmp_path, engine.World(now=lambda: T0, admit_run=probe))
    assert got["verdict"] == "admit"
    (call,) = probe.calls
    assert call["argv"] == [str(tmp_path / "home" / "bin" / "ko-admit"), "--plan-dir",
                            f"{tmp_path}/x"]
    assert call["cwd"] == str(tmp_path) and call["timeout"] == 7
    assert call["env"]["ZAMU_PLAN_DIR"] == str(tmp_path)
    assert call["env"]["ZAMU_PLAN"] == plan.name
    assert store.read(tmp_path)["admit"]["verdict"] == "admit"


def test_exit_75_holds_with_the_reason(tmp_path):
    plan = setup(tmp_path)
    got = engine.plan_admit(plan, tmp_path, engine.World(now=lambda: T0, admit_run=hold()))
    assert got["verdict"] == "held" and got["reason"] == "work hours until 18:00 MST"
    assert plan_admit.held(got)


@pytest.mark.parametrize("probe,why", [
    (Probe(1, "", "gh: not logged in"), "exit 1"),
    (Probe(0, "not json"), "output"),
    (Probe(75, "[1, 2]"), "output"),
    (Probe(0, json.dumps({"until": "tomorrow-ish"})), "until"),
    (Probe(raises=subprocess.TimeoutExpired(["x"], 30)), "timed out"),
    (Probe(raises=FileNotFoundError("no such file: ko-admit")), "could not run"),
])
def test_anything_else_is_could_not_look_and_holds(tmp_path, probe, why):
    plan = setup(tmp_path)
    got = engine.plan_admit(plan, tmp_path, engine.World(now=lambda: T0, admit_run=probe))
    assert got["verdict"] == "unknown" and why in got["reason"]
    assert plan_admit.held(got)


def test_until_is_respected_across_processes_then_rechecked(tmp_path):
    plan = setup(tmp_path)
    until = T0 + dt.timedelta(hours=6)
    probe = hold(until=until)
    engine.plan_admit(plan, tmp_path, engine.World(now=lambda: T0, admit_run=probe))
    later = T0 + dt.timedelta(hours=1)
    got = engine.plan_admit(plan, tmp_path, engine.World(now=lambda: later, admit_run=probe))
    assert len(probe.calls) == 1 and got["verdict"] == "held"
    after = until + dt.timedelta(minutes=1)
    probe.rc, probe.out = 0, ""
    got = engine.plan_admit(plan, tmp_path, engine.World(now=lambda: after, admit_run=probe))
    assert len(probe.calls) == 2 and got["verdict"] == "admit"


def test_without_until_each_process_asks_again_but_one_world_asks_once(tmp_path):
    plan = setup(tmp_path)
    probe = hold()
    w = engine.World(now=lambda: T0, admit_run=probe)
    engine.plan_admit(plan, tmp_path, w)
    engine.plan_admit(plan, tmp_path, w)
    assert len(probe.calls) == 1
    engine.plan_admit(plan, tmp_path, engine.World(now=lambda: T0, admit_run=probe))
    assert len(probe.calls) == 2


def test_force_ignores_until(tmp_path):
    plan = setup(tmp_path)
    probe = hold(until=T0 + dt.timedelta(hours=6))
    w = engine.World(now=lambda: T0, admit_run=probe)
    engine.plan_admit(plan, tmp_path, w)
    engine.plan_admit(plan, tmp_path, engine.World(now=lambda: T0, admit_run=probe), force=True)
    assert len(probe.calls) == 2


# --- every launch path consults it -----------------------------------------------------------

def launch_setup(tmp_path, monkeypatch):
    monkeypatch.setattr('zamu.launch.worktree_exists', lambda p: True)
    monkeypatch.setattr('zamu.launch.execute', lambda ln, run: {'pane': '%1'})
    return setup(tmp_path)


def test_a_held_plan_does_not_launch(tmp_path, monkeypatch):
    plan = launch_setup(tmp_path, monkeypatch)
    w = engine.World(now=lambda: T0, admit_run=hold())
    (ln,) = engine.prepare(plan, tmp_path, Config(), w, ["a"])
    with pytest.raises(engine.AdmitHeld, match="work hours"):
        engine.commit_launch(plan, tmp_path, Config(), w, ln)
    assert store.read(tmp_path)["items"].get("a", {}).get("state") != "running"
    assert issubclass(engine.AdmitHeld, engine.BusyError)


def test_an_admitting_plan_launches(tmp_path, monkeypatch):
    plan = launch_setup(tmp_path, monkeypatch)
    w = engine.World(now=lambda: T0, admit_run=Probe(0))
    (ln,) = engine.prepare(plan, tmp_path, Config(), w, ["a"])
    engine.commit_launch(plan, tmp_path, Config(), w, ln)
    assert store.read(tmp_path)["items"]["a"]["state"] == "running"


def test_override_launches_and_is_logged_with_reason_and_actor(tmp_path, monkeypatch):
    monkeypatch.setenv("ZAMU_USER", "daniel")
    plan = launch_setup(tmp_path, monkeypatch)
    probe = hold()
    w = engine.World(now=lambda: T0, admit_run=probe, pane=lambda: "%9")
    (ln,) = engine.prepare(plan, tmp_path, Config(), w, ["a"])
    engine.commit_launch(plan, tmp_path, Config(), w, ln,
                         admit_override="Daniel: start it now, Q-ABCD")
    assert probe.calls == []
    assert store.read(tmp_path)["items"]["a"]["state"] == "running"
    events = [json.loads(x) for x in (tmp_path / "events.jsonl").read_text().splitlines()]
    (ev,) = [e for e in events if e["what"] == "admit_override"]
    assert ev["item"] == "a" and ev["reason"] == "Daniel: start it now, Q-ABCD"
    assert ev["actor"] == "daniel" and ev["pane"] == "%9"


def test_a_pm_relaunch_of_a_dead_worker_is_held(tmp_path, monkeypatch):
    plan = launch_setup(tmp_path, monkeypatch)
    with store.transaction(tmp_path) as doc:
        doc["items"]["a"] = {"state": "running", "worker": "dead", "session": "s1",
                             "engine": "claude", "worktree": "/r/.worktrees/a"}
    w = engine.World(now=lambda: T0, admit_run=hold())
    (ln,) = engine.prepare(plan, tmp_path, Config(), w, ["a"], relaunch=True)
    with pytest.raises(engine.AdmitHeld):
        engine.commit_launch(plan, tmp_path, Config(), w, ln)


def admit_plan(d, probe_path="admit-probe"):
    body = (d / "plan.toml").read_text().replace("[plan]\n", f'[plan]\nadmit = ["{probe_path}"]\n', 1)
    (d / "plan.toml").write_text(body)


def test_watcher_autolaunch_is_held_and_tells_the_pm_once_per_transition(tmp_path, monkeypatch):
    monkeypatch.setenv("ZAMU_MAX_WORKERS", "2")
    d = tw._setup(tmp_path, items=1)
    admit_plan(d)
    c, ran = tw.FakeCoord(), []
    engine.attach(d, engine.World(now=lambda: T0), str(tmp_path), "pm-x", "%1", "bakobo")
    probe = hold()

    def base():
        w = tw._world(c, ran)()
        w.admit_run = probe
        return w
    t = watch.tick(d, config.load(), base, oracles_due=True)
    assert t.launched == []
    assert len(probe.calls) == 1  # once per tick, though two paths asked
    assert any(x == "admit: held (work hours until 18:00 MST)" for x in t.changes)
    assert "admit: held (work hours until 18:00 MST)" in c.msgs[-1][2]
    n = len(c.msgs)
    t = watch.tick(d, config.load(), base, oracles_due=False)
    assert not t.news and len(c.msgs) == n
    events = [json.loads(x) for x in (d / "events.jsonl").read_text().splitlines()]
    assert [e for e in events if e["what"] == "launch_hold" and e.get("reason") == "admit"]

    probe.rc, probe.out = 0, ""
    t = watch.tick(d, config.load(), base, oracles_due=False)
    assert [x.split()[0] for x in t.launched] == ["i0"]
    assert "admit: hold ended" in t.changes
    assert "admit: hold ended" in c.msgs[-1][2]


def test_watcher_does_not_probe_when_nothing_could_launch(tmp_path):
    d = tw._setup(tmp_path, items=1)
    admit_plan(d)
    with store.transaction(d) as doc:
        doc["items"]["i0"] = {"state": "done"}
    probe = hold()

    def base():
        w = tw._world(tw.FakeCoord(), [])()
        w.admit_run = probe
        return w
    watch.tick(d, config.load(), base, oracles_due=False, notify=False)
    assert probe.calls == []


def test_all_plan_cycle_skips_a_held_plan(tmp_path, monkeypatch):
    monkeypatch.setenv("ZAMU_MAX_WORKERS", "2")
    d = tw._setup(tmp_path, items=1)
    admit_plan(d)
    probe = hold()

    def base():
        w = tw._world(tw.FakeCoord(), [])()
        w.admit_run = probe
        return w
    ticks = watch.cycle(None, config.load(), base, oracles_due=False, notify=False)
    assert all(not t.launched for t in ticks)
    probe.rc, probe.out = 0, ""
    ticks = watch.cycle(None, config.load(), base, oracles_due=False, notify=False)
    assert [x.split()[0] for t in ticks for x in t.launched] == ["i0"]


def test_pr_revive_of_a_dead_worker_waits_while_held_and_keeps_its_news(tmp_path):
    plan, d = tp.revivable(tmp_path)
    admit_plan(d)
    plan = tp.load_named(d, d.name)
    w = tp.launch_world([])
    w.admit_run = hold()
    with pytest.raises(engine.AdmitHeld):
        engine.revive(plan, d, config.load(), w, "a", engine.revive_for_prs(plan, d)["a"])
    assert list(engine.revive_for_prs(plan, d)) == ["a"]


def test_pr_resume_of_a_parked_worker_waits_while_held(tmp_path):
    plan, d = tp.revivable(tmp_path, parked=True)
    admit_plan(d)
    plan = tp.load_named(d, d.name)
    w = tp.launch_world([])
    w.admit_run = hold()
    with pytest.raises(engine.AdmitHeld):
        engine.revive(plan, d, config.load(), w, "a", engine.revive_for_prs(plan, d)["a"])


def test_resume_of_a_parked_worker_is_held(tmp_path):
    plan, d = tp.revivable(tmp_path, parked=True)
    admit_plan(d)
    plan = tp.load_named(d, d.name)
    w = tp.launch_world([])
    w.admit_run = hold()
    (ln,) = engine.prepare(plan, d, config.load(), w, ["a"], parked=True, unblocked="ok")
    with pytest.raises(engine.AdmitHeld):
        engine.commit_launch(plan, d, config.load(), w, ln)


# --- what people see -------------------------------------------------------------------------

def test_board_shows_a_held_plan_on_one_line(tmp_path):
    plan = setup(tmp_path)
    engine.plan_admit(plan, tmp_path, engine.World(now=lambda: T0, admit_run=hold()))
    board = render.board(plan, store.read(tmp_path), Config(), T0)
    assert "admit: held (work hours until 18:00 MST)" in board.splitlines()
    engine.plan_admit(plan, tmp_path, engine.World(now=lambda: T0, admit_run=Probe(0)))
    assert "admit:" not in render.board(plan, store.read(tmp_path), Config(), T0)


def test_board_says_could_not_look(tmp_path):
    plan = setup(tmp_path)
    engine.plan_admit(plan, tmp_path, engine.World(now=lambda: T0, admit_run=Probe(3, "", "boom")))
    board = render.board(plan, store.read(tmp_path), Config(), T0)
    assert any(line.startswith("admit: held (could not look: ") for line in board.splitlines())


class FakeWorld:
    def __init__(self, probe):
        self.probe = probe

    def __call__(self):
        w = engine.World(now=lambda: T0, admit_run=self.probe)
        return w


def cli_plan(tmp_path, monkeypatch, probe):
    d = config.plans_dir() / "p"
    d.mkdir(parents=True)
    (d / "plan.toml").write_text(ADMIT + f'[items.a]\ntitle="A"\nkind="build"\nrepo="{tmp_path}"\n'
                                 'oracle="manual"\n')
    monkeypatch.setattr(cli, "world", FakeWorld(probe))
    monkeypatch.setattr('zamu.launch.worktree_exists', lambda p: True)
    monkeypatch.setattr('zamu.launch.default_branch', lambda repo, run=None: "main")
    monkeypatch.setattr('zamu.launch.branch_exists', lambda repo, b, run=None: False)
    return d


def test_zamu_admit_prints_the_verdict_and_mirrors_the_exit(tmp_path, monkeypatch, capsys):
    cli_plan(tmp_path, monkeypatch, hold())
    assert cli.main(["admit", "--plan", "p"]) == 75
    out = capsys.readouterr().out
    assert "held" in out and "work hours until 18:00 MST" in out and "took" in out
    monkeypatch.setattr(cli, "world", FakeWorld(Probe(0, json.dumps({"reason": "off hours"}))))
    assert cli.main(["admit", "--plan", "p"]) == 0
    monkeypatch.setattr(cli, "world", FakeWorld(Probe(9)))
    assert cli.main(["admit", "--plan", "p"]) == 2


def test_dry_run_prints_the_commands_despite_a_hold(tmp_path, monkeypatch, capsys):
    cli_plan(tmp_path, monkeypatch, hold())
    assert cli.main(["launch", "--plan", "p", "a"]) == 0
    out = capsys.readouterr().out
    assert "tmux" in out and "admit held (work hours until 18:00 MST)" in out
    assert "dry run" in out


def test_launch_go_refuses_while_held_and_override_launches(tmp_path, monkeypatch, capsys):
    d = cli_plan(tmp_path, monkeypatch, hold())
    monkeypatch.setattr('zamu.launch.execute', lambda ln, run: {'pane': '%1'})
    assert cli.main(["launch", "--plan", "p", "a", "--go"]) == 2
    assert "work hours" in capsys.readouterr().err
    assert cli.main(["launch", "--plan", "p", "a", "--go", "--admit-override",
                     "Daniel said go"]) == 0
    assert store.read(d)["items"]["a"]["state"] == "running"


def test_portfolio_shows_a_held_plan(tmp_path, monkeypatch):
    from zamu import portfolio
    d = cli_plan(tmp_path, monkeypatch, hold())
    plan = parse((d / "plan.toml").read_text(), d / "plan.toml")
    engine.plan_admit(plan, d, engine.World(now=lambda: T0, admit_run=hold()))
    data = portfolio.snapshot(config.load(), engine.World(now=lambda: T0))
    (row,) = [p for p in data["plans"] if p["name"] == "p"]
    assert row["admit"] == "held (work hours until 18:00 MST)"
    assert "admit: held (work hours until 18:00 MST)" in portfolio.board(data)


# --- review round 1 ----------------------------------------------------------------------------

def test_a_saved_until_does_not_outlive_a_change_to_the_hook(tmp_path):
    plan = setup(tmp_path)
    engine.plan_admit(plan, tmp_path, engine.World(
        now=lambda: T0, admit_run=Probe(0, json.dumps({"until": (T0 + dt.timedelta(hours=6)).isoformat()}))))
    changed = parse('[plan]\nadmit = ["other-hook"]\n' + ITEM, tmp_path / "plan.toml")
    probe = hold()
    got = engine.plan_admit(changed, tmp_path, engine.World(now=lambda: T0, admit_run=probe))
    assert len(probe.calls) == 1 and got["verdict"] == "held"


def test_a_null_until_is_could_not_look(tmp_path):
    plan = setup(tmp_path)
    got = engine.plan_admit(plan, tmp_path, engine.World(
        now=lambda: T0, admit_run=Probe(0, '{"until": null}')))
    assert got["verdict"] == "unknown"


def test_whitespace_output_is_no_output(tmp_path):
    plan = setup(tmp_path)
    got = engine.plan_admit(plan, tmp_path, engine.World(now=lambda: T0, admit_run=Probe(0, "\n")))
    assert got["verdict"] == "admit"


@pytest.mark.parametrize("bad", ["inf", "nan"])
def test_check_rejects_a_non_finite_timeout(tmp_path, bad):
    with pytest.raises(PlanError, match="admit_timeout_seconds"):
        parse(ADMIT + f"admit_timeout_seconds = {bad}\n" + ITEM, tmp_path / "plan.toml")


def test_a_dry_run_with_an_override_still_asks_and_says_both(tmp_path, monkeypatch, capsys):
    probe = hold()
    cli_plan(tmp_path, monkeypatch, probe)
    assert cli.main(["launch", "--plan", "p", "a", "--admit-override", "Daniel said go"]) == 0
    out = capsys.readouterr().out
    assert len(probe.calls) == 1
    assert "admit held (work hours until 18:00 MST), overridden (Daniel said go)" in out


def test_an_expired_hold_is_asked_again_and_reported_from_the_answer(tmp_path):
    d = tw._setup(tmp_path, items=1)
    admit_plan(d)
    plan = tp.load_named(d, "p")
    engine.plan_admit(plan, d, engine.World(now=lambda: T0, admit_run=hold(until=T0 + dt.timedelta(hours=1))))
    with store.transaction(d) as doc:
        doc["items"]["i0"] = {"state": "done"}  # nothing wants a launch
    c = tw.FakeCoord()
    engine.attach(d, engine.World(now=lambda: T0), str(tmp_path), "pm-x", "%1", "s")
    probe = hold("still blocked")

    def base(at):
        def make():
            w = tw._world(c, [])()
            w.now = lambda: at
            w.admit_run = probe
            return w
        return make
    t = watch.tick(d, config.load(), base(T0), oracles_due=False)
    assert any(x.startswith("admit: held") for x in t.changes) and probe.calls == []
    # Past until, the hook is asked; it still holds, so nothing is said to have ended.
    t = watch.tick(d, config.load(), base(T0 + dt.timedelta(hours=2)), oracles_due=False)
    assert len(probe.calls) == 1 and "admit: hold ended" not in t.changes
    probe.rc, probe.out = 0, ""
    later = T0 + dt.timedelta(hours=3)
    t = watch.tick(d, config.load(), base(later), oracles_due=False)
    assert "admit: hold ended" not in t.changes  # no until on the new hold, so not asked
    assert len(probe.calls) == 1


def test_one_world_does_not_reuse_another_hooks_answer(tmp_path):
    plan = setup(tmp_path)
    w = engine.World(now=lambda: T0, admit_run=Probe(0))
    engine.plan_admit(plan, tmp_path, w)
    changed = parse('[plan]\nadmit = ["other-hook"]\n' + ITEM, tmp_path / "plan.toml")
    w.admit_run = hold()
    assert engine.plan_admit(changed, tmp_path, w)["verdict"] == "held"


def test_a_previous_hooks_hold_is_not_shown_or_announced(tmp_path):
    d = tw._setup(tmp_path, items=1)
    admit_plan(d, "old-hook")
    plan = tp.load_named(d, "p")
    engine.plan_admit(plan, d, engine.World(now=lambda: T0, admit_run=hold("old rule")))
    with store.transaction(d) as doc:
        doc["items"]["i0"] = {"state": "done"}
    (d / "plan.toml").write_text((d / "plan.toml").read_text().replace("old-hook", "new-hook"))
    plan = tp.load_named(d, "p")
    assert render.admit_line(plan, store.read(d), T0) == ""
    t = watch.tick(d, config.load(), lambda: tw._world(tw.FakeCoord(), [])(), oracles_due=False,
                   notify=False)
    assert not any("old rule" in x for x in t.changes)


def test_go_with_an_override_does_not_run_the_hook(tmp_path, monkeypatch, capsys):
    probe = hold()
    cli_plan(tmp_path, monkeypatch, probe)
    monkeypatch.setattr('zamu.launch.execute', lambda ln, run: {'pane': '%1'})
    assert cli.main(["launch", "--plan", "p", "a", "--go", "--admit-override", "Daniel said go"]) == 0
    assert probe.calls == []


def test_a_failed_pm_message_leaves_the_hold_news_owed(tmp_path):
    d = tw._setup(tmp_path, items=1)
    admit_plan(d)

    class Failing(tw.FakeCoord):
        ok = False

        def msg(self, repo, target, text):
            self.msgs.append((repo, target, text))
            return self.ok, "inbox full"
    c = Failing()
    engine.attach(d, engine.World(now=lambda: T0), str(tmp_path), "pm-x", "%1", "s")
    probe = hold()

    def base():
        w = tw._world(c, [])()
        w.admit_run = probe
        return w
    watch.tick(d, config.load(), base, oracles_due=False)
    c.ok = True
    t = watch.tick(d, config.load(), base, oracles_due=False)
    assert any(x.startswith("admit: held") for x in t.changes)


def test_an_expired_hold_stays_on_the_board_until_the_hook_clears_it(tmp_path):
    plan = setup(tmp_path)
    engine.plan_admit(plan, tmp_path, engine.World(now=lambda: T0, admit_run=hold(until=T0 + dt.timedelta(hours=1))))
    later = T0 + dt.timedelta(hours=2)
    assert render.admit_line(plan, store.read(tmp_path), later).startswith("held (")


def test_a_previous_hooks_hold_does_not_count_as_friction(tmp_path):
    plan = setup(tmp_path)
    engine.plan_admit(plan, tmp_path, engine.World(now=lambda: T0, admit_run=hold()))
    changed = parse('[plan]\nadmit = ["other-hook"]\n' + ITEM, tmp_path / "plan.toml")
    with store.transaction(tmp_path) as doc:
        engine._record_launch_holds(changed, tmp_path, doc, Config(), {}, T0)
        assert "friction_holds" not in doc
