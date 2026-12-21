"""Ready launches account for every candidate and the current admission gates."""

import os
from types import SimpleNamespace

import pytest

from zamu import cli, engine, watch
from zamu.config import Config
from zamu.plan import parse
from test_watch import FakeCoord, _setup as watch_setup, _world as watch_world


def plan_with_items(tmp_path, engines, admit=""):
    body = "[plan]\nautolaunch=true\n" + admit
    for n, name in enumerate(engines):
        body += (f"[items.i{n}]\ntitle=\"Item {n}\"\nkind=\"build\"\n"
                 f"repo=\"/r{n}\"\noracle=\"manual\"\nengine=\"{name}\"\n")
    return parse(body, tmp_path / "plan.toml")


def test_ready_fills_free_slots_across_budgeted_engines(tmp_path):
    plan = plan_with_items(tmp_path, ["claude", "codex", "claude", "codex"])
    cfg = Config(max_workers=3, engines={"claude": ("claude",), "codex": ("codex",)},
                 budgets={"claude": ("budget", "claude"), "codex": ("budget", "codex")})
    world = engine.World(run=lambda argv: (0, "{}", ""))
    assert engine.ready_to_fill(plan, tmp_path, cfg, world) == ["i0", "i1"]
    assert engine.ready_launch_reasons(plan, tmp_path, cfg, world) == {
        "i2": "claude budget: one launch per pass",
        "i3": "codex budget: one launch per pass",
    }


def test_ready_fills_all_slots_without_metered_gates(tmp_path):
    plan = plan_with_items(tmp_path, ["claude"] * 4)
    cfg = Config(max_workers=3)
    world = engine.World()
    assert engine.ready_to_fill(plan, tmp_path, cfg, world) == ["i0", "i1", "i2"]
    assert engine.ready_launch_reasons(plan, tmp_path, cfg, world) == {"i3": "3 of 3 slots used"}


def test_unreadable_admission_falls_back_to_slot_cap(tmp_path):
    plan = plan_with_items(tmp_path, ["claude"] * 3)
    cfg = Config(max_workers=3, admission=("headroom",))
    world = engine.World(run=lambda argv: (2, "", "probe offline"))
    assert engine.ready_launch_plan(plan, tmp_path, cfg, world) == (["i0", "i1", "i2"], {})


@pytest.mark.parametrize("gate", ["unmetered", "unknown"])
def test_global_watcher_fills_slots_without_a_metered_gate(tmp_path, gate):
    d = watch_setup(tmp_path, items=4)
    path = d / "plan.toml"
    body = path.read_text()
    for n in range(4):
        body = body.replace(f"[items.i{n}]\n", f'[items.i{n}]\nengine="codex"\n')
    path.write_text(body)
    cfg = Config(max_workers=3, engines={"claude": ("claude",), "codex": ("codex",)},
                 budgets={"claude": ("probe",)} if gate == "unmetered" else {},
                 admission=("headroom",) if gate == "unknown" else ())
    coord, ran = FakeCoord(), []

    def world():
        w = watch_world(coord, ran)()
        original = w.run
        w.run = lambda argv: ((2, "", "probe offline") if argv[0] == "headroom" else
                              (0, "{}", "") if argv[0] == "probe" else original(argv))
        return w

    (tick,) = watch.cycle(None, cfg, world, oracles_due=False, notify=False)
    assert [line.split()[0] for line in tick.launched] == ["i0", "i1", "i2"]
    assert tick.ready_holds["i3"] == "3 of 3 slots used"


def test_ready_names_the_provisional_engine_cap_holder(tmp_path):
    plan = plan_with_items(tmp_path, ["claude", "claude", "codex"])
    cfg = Config(engine_caps={"claude": 1}, engines={"claude": ("claude",),
                                                   "codex": ("codex",)})
    selected, reasons = engine.ready_launch_plan(plan, tmp_path, cfg, engine.World())
    assert selected == ["i0", "i2"]
    assert reasons == {"i1": "engine: claude cap 1 held by i0"}


def test_ready_explains_cpu_refusal_per_item(tmp_path, monkeypatch, capsys):
    plan = plan_with_items(tmp_path, ["claude", "codex"])
    cfg = Config(max_workers=3, admission=("headroom",),
                 engines={"claude": ("claude",), "codex": ("codex",)})
    world = engine.World(run=lambda argv: (75, "not now: CPU stall 78% vs 40%", ""))
    monkeypatch.setattr(cli, "_load", lambda args: (plan, tmp_path))
    monkeypatch.setattr(cli.config, "load", lambda: cfg)
    monkeypatch.setattr(cli, "world", lambda: world)
    args = SimpleNamespace(items=[], ready=True, relaunch=False, go=True, admit_override="")
    assert cli.cmd_launch(args) == 0
    out = capsys.readouterr().out
    assert "i0: CPU stall 78% vs 40%" in out
    assert "i1: CPU stall 78% vs 40%" in out
    assert "no ready build items" not in out


def test_ready_go_attempts_each_selected_engine(tmp_path, monkeypatch, capsys):
    plan = plan_with_items(tmp_path, ["claude", "codex", "claude"])
    cfg = Config(engines={"claude": ("claude",), "codex": ("codex",)},
                 budgets={"claude": ("probe", "claude"), "codex": ("probe", "codex")})
    world = engine.World(run=lambda argv: (0, "{}", ""))
    monkeypatch.setattr(cli, "_load", lambda args: (plan, tmp_path))
    monkeypatch.setattr(cli.config, "load", lambda: cfg)
    monkeypatch.setattr(cli, "world", lambda: world)
    monkeypatch.setattr(cli.engine, "prepare", lambda plan, d, cfg, w, ids, **kw: [
        SimpleNamespace(item=ids[0], worktree="/r", session="s", resume=False,
                        tier="", model="", reasoning_effort="", steps=[])])
    launched = []
    monkeypatch.setattr(cli.engine, "commit_launch", lambda plan, d, cfg, w, ln, **kw:
                        launched.append(ln.item) or {"pane": "%1"})
    args = SimpleNamespace(items=[], ready=True, relaunch=False, go=True, admit_override="")
    assert cli.cmd_launch(args) == 0
    assert launched == ["i0", "i1"]
    assert "i2: claude budget: one launch per pass" in capsys.readouterr().out


def test_ready_go_names_plan_admit_hold_for_all_items(tmp_path, monkeypatch, capsys):
    plan = plan_with_items(tmp_path, ["claude", "claude"], 'admit=["hours"]\n')
    cfg = Config()
    monkeypatch.setattr(cli, "_load", lambda args: (plan, tmp_path))
    monkeypatch.setattr(cli.config, "load", lambda: cfg)
    monkeypatch.setattr(cli, "world", lambda: engine.World())
    monkeypatch.setattr(cli.engine, "plan_admit", lambda *a, **k:
                        {"verdict": "held", "reason": "outside work hours"})
    args = SimpleNamespace(items=[], ready=True, relaunch=False, go=True, admit_override="")
    assert cli.cmd_launch(args) == 0
    out = capsys.readouterr().out
    assert "i0: admit hook held: outside work hours" in out
    assert "i1: admit hook held: outside work hours" in out


def test_watch_logs_each_ready_hold_without_paging_pm(tmp_path, monkeypatch):
    lines = []
    tick = watch.Tick("p")
    tick.ready_holds = {"i0": "CPU stall 78% vs 40%", "i1": "CPU stall 78% vs 40%"}
    monkeypatch.setattr(watch, "cycle", lambda *a, **k: [tick])
    monkeypatch.setattr(watch, "log", lines.append)
    monkeypatch.setattr(watch, "_single_instance", lambda name: os.open(tmp_path / "lock", os.O_CREAT | os.O_RDWR))
    assert watch.run(None, 1, 60, True, False, lambda: engine.World()) == 0
    assert any("p/i0: CPU stall 78% vs 40%" in line for line in lines)
    assert any("p/i1: CPU stall 78% vs 40%" in line for line in lines)
    assert not tick.news


def test_watch_names_budget_pacing_after_another_launch(tmp_path):
    plan = plan_with_items(tmp_path, ["claude", "claude"])
    cfg = Config(budgets={"claude": ("probe",)})
    tick = watch.Tick("p", budget_readings={"claude": {"verdict": "admit"}})
    holds = watch._ready_holds(plan, tmp_path, cfg, tick, launched_engines={"claude"})
    assert holds == {"i0": "claude budget: one launch per pass",
                     "i1": "claude budget: one launch per pass"}


def test_watch_uses_late_cpu_refusal_for_every_ready_item(tmp_path):
    plan = plan_with_items(tmp_path, ["claude", "codex"])
    cfg = Config(admission=("headroom",))
    holds = watch._ready_holds(plan, tmp_path, cfg, watch.Tick("p"),
                                box_refusal="the box is busy, so launches wait: CPU stall")
    assert holds == {"i0": "the box is busy, so launches wait: CPU stall",
                     "i1": "the box is busy, so launches wait: CPU stall"}
