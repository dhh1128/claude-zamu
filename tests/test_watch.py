"""The watcher: autolaunch into free slots, and wake the PM only with news."""

from __future__ import annotations

import datetime as dt
import json
import os
from pathlib import Path

from zamu import cli, config, engine, store, watch
from zamu.coord import Coord

from fakes import make_repo

T0 = dt.datetime(2026, 10, 12, 12, 0, tzinfo=dt.timezone.utc)


def test_watch_default_interval_limits_steady_cpu_share():
    args = cli.build_parser().parse_args(['watch', '--once'])
    assert args.interval == 100.0


def test_watch_dry_run_is_one_read_only_snapshot_pass(tmp_path):
    d = _setup(tmp_path, autolaunch=True, items=1)
    before_plan = (d / 'plan.toml').read_bytes()
    before_state = (d / 'state.json').read_bytes() if (d / 'state.json').exists() else None
    c, ran = FakeCoord(), []
    ticks = watch.dry_run(None, config.Config(max_workers=1), _world(c, ran))
    assert len(ticks) == 1 and ticks[0].plan == 'p'
    assert not ticks[0].launched and not c.msgs
    assert not [a for a in ran if a[:2] == ['tmux', 'new-window']]
    assert (d / 'plan.toml').read_bytes() == before_plan
    assert ((d / 'state.json').read_bytes() if (d / 'state.json').exists() else None) == before_state
    assert cli.build_parser().parse_args(['watch', '--dry-run']).dry_run


class FakeCoord(Coord):
    def __init__(self):
        self.msgs = []
        self.binary = "session-coord"

    def live_sessions(self, repo):
        return None

    def live_target(self, repo, target):
        return None

    def ask_add(self, repo, tag, kind, text, depends_on=()):
        return True, f"filed {tag}"

    def msg(self, repo, target, text):
        self.msgs.append((repo, target, text))
        return True, ""


def _setup(tmp_path, autolaunch=True, items=3):
    for n in range(items):
        make_repo(tmp_path, f"r{n}")
    d = config.plans_dir() / "p"
    d.mkdir(parents=True)
    body = f"[plan]\nautolaunch = {'true' if autolaunch else 'false'}\n"
    for n in range(items):
        body += (f'[items.i{n}]\ntitle="Item {n}"\nkind="build"\n'
                 f'repo="{tmp_path / "repos" / f"r{n}"}"\noracle="manual"\n')
    (d / "plan.toml").write_text(body)
    return d


def _world(coord, ran):
    def run(argv):
        ran.append(list(argv))
        if argv[:2] == ["tmux", "new-window"]:
            return 0, f"%{200 + len(ran)}\n", ""
        if argv[:2] == ["git", "-C"] and "symbolic-ref" in argv:
            return 0, "origin/main\n", ""
        if "rev-parse" in argv:
            return 1, "", ""
        return 0, "", ""
    return lambda: engine.World(coord=coord, run=run, now=lambda: T0,
                                pane_has_session=lambda p, s: True)


def test_autolaunch_fills_free_slots_and_tells_the_pm_once(tmp_path, monkeypatch):
    monkeypatch.setenv("ZAMU_MAX_WORKERS", "2")
    d = _setup(tmp_path)
    c, ran = FakeCoord(), []
    engine.attach(d, engine.World(now=lambda: T0), str(tmp_path), "pm-x", "%1", "bakobo")
    t = watch.tick(d, config.load(), _world(c, ran), oracles_due=True)
    assert [l.split()[0] for l in t.launched] == ["i0", "i1"]
    tmux = [a for a in ran if a[:2] == ["tmux", "new-window"]]
    assert len(tmux) == 2 and all(a[a.index("-t") + 1] == "bakobo:" for a in tmux)
    ((repo, target, text),) = c.msgs
    assert target == "pm-x" and "launched i0" in text and "zamu board --plan p" in text

    # Nothing new: no launch (cap reached), no message.
    t = watch.tick(d, config.load(), _world(c, ran), oracles_due=False)
    assert not t.news and len(c.msgs) == 1

    # A slot frees: the next tick fills it, without anyone being asked.
    engine.mark(watch.load(d / "plan.toml", "p"), d, engine.World(now=lambda: T0), "i0", "done", "")
    t = watch.tick(d, config.load(), _world(c, ran), oracles_due=False)
    assert [l.split()[0] for l in t.launched] == ["i2"]


def test_unmapped_tier_does_not_stop_another_autolaunch(tmp_path, monkeypatch):
    monkeypatch.setenv("ZAMU_MAX_WORKERS", "1")
    d = _setup(tmp_path, items=2)
    p = d / "plan.toml"
    p.write_text(p.read_text().replace('[items.i0]\n', '[items.i0]\ntier="deep"\n'))
    c, ran = FakeCoord(), []
    t = watch.tick(d, config.load(), _world(c, ran), oracles_due=False)
    assert [line.split()[0] for line in t.launched] == ["i1"]
    assert any("i0" in line and "no model for tier" in line for line in t.attention)


def test_without_autolaunch_nothing_is_launched(tmp_path):
    d = _setup(tmp_path, autolaunch=False)
    c, ran = FakeCoord(), []
    t = watch.tick(d, config.load(), _world(c, ran), oracles_due=True)
    assert t.launched == [] and not [a for a in ran if a[:2] == ["tmux", "new-window"]]


def test_oracle_edit_between_watch_passes_uses_the_new_text(tmp_path):
    d = _setup(tmp_path, autolaunch=False, items=1)
    path = d / "plan.toml"
    path.write_text(path.read_text().replace('oracle="manual"', 'oracle="cmd:exit 1"'))
    c, ran = FakeCoord(), []

    watch.tick(d, config.load(), _world(c, ran), oracles_due=True)
    assert store.read(d)["items"]["i0"]["oracle"]["ok"] is False

    old_mtime = path.stat().st_mtime_ns
    path.write_text(path.read_text().replace('oracle="cmd:exit 1"', 'oracle="cmd:exit 0"'))
    os.utime(path, ns=(old_mtime, old_mtime))
    watch.tick(d, config.load(), _world(c, ran), oracles_due=True)

    assert store.read(d)["items"]["i0"]["state"] == "done"
    events = [json.loads(line) for line in (d / "events.jsonl").read_text().splitlines()]
    completion = [e for e in events if e["what"] == "oracle" and e.get("ok") is True]
    assert completion[-1]["oracle"] == ["cmd:exit 0"]


def test_removed_dependency_disappears_on_next_watch_pass(tmp_path):
    d = _setup(tmp_path, autolaunch=False, items=2)
    path = d / 'plan.toml'
    path.write_text(path.read_text().replace('[items.i1]\n',
                                             '[items.i1]\ndepends_on=["i0"]\n'))
    engine.mark(watch.load(path, 'p'), d, engine.World(now=lambda: T0), 'i0',
                'abandoned', 'superseded')
    c, ran = FakeCoord(), []
    before = watch.tick(d, config.load(), _world(c, ran), oracles_due=False, notify=False)
    assert any('i1: stranded behind abandoned i0' in line for line in before.attention)

    path.write_text(path.read_text().replace('depends_on=["i0"]\n', ''))
    after = watch.tick(d, config.load(), _world(c, ran), oracles_due=False, notify=False)
    assert not after.plan_changed
    assert not any('stranded behind' in line for line in after.attention)
    assert not any('stranded behind' in line for line in
                   watch.render.summary(watch.load(path, 'p'), store.read(d),
                                        config.load(), T0)['attention'])


def test_unchanged_plan_without_workers_skips_quiet_pass_but_reloads_edit(tmp_path, monkeypatch):
    d = _setup(tmp_path, autolaunch=False, items=1)
    path = d / 'plan.toml'
    c, ran = FakeCoord(), []
    original = engine.pulse
    calls = []

    def counted(*args, **kwargs):
        calls.append(1)
        return original(*args, **kwargs)

    monkeypatch.setattr(engine, 'pulse', counted)
    first = watch.tick(d, config.load(), _world(c, ran), oracles_due=False, notify=False)
    quiet = watch.tick(d, config.load(), _world(c, ran), oracles_due=False, notify=False)
    assert not first.skipped and quiet.skipped and len(calls) == 1

    path.write_text(path.read_text().replace('title="Item 0"', 'title="Renamed"'))
    changed = watch.tick(d, config.load(), _world(c, ran), oracles_due=False, notify=False)
    assert not changed.skipped and len(calls) == 2


def test_oracle_edit_during_watch_pass_cannot_complete_from_old_text(tmp_path):
    d = _setup(tmp_path, autolaunch=False, items=1)
    path = d / "plan.toml"
    path.write_text(path.read_text().replace('oracle="manual"', 'oracle="cmd:old"'))
    c, ran = FakeCoord(), []
    checked = []

    def base_world():
        world = _world(c, ran)()

        def oracle_run(argv, cwd, timeout):
            checked.append(argv[-1])
            if argv[-1] == "old":
                path.write_text(path.read_text().replace('oracle="cmd:old"',
                                                        'oracle="cmd:new"'))
                return 0, ""
            return 1, ""

        world.oracle_run = oracle_run
        return world

    first = watch.tick(d, config.load(), base_world, oracles_due=True)
    assert first.plan_changed
    assert store.read(d)["items"].get("i0", {}).get("state") != "done"

    watch.tick(d, config.load(), base_world, oracles_due=True)
    assert checked == ["old", "new"]
    assert store.read(d)["items"]["i0"]["oracle"]["ok"] is False
    assert not any(e.get("ok") is True and e["what"] == "oracle" for e in
                   (json.loads(line) for line in (d / "events.jsonl").read_text().splitlines()))


def test_unreadable_plan_during_oracle_pass_does_not_complete(tmp_path):
    d = _setup(tmp_path, autolaunch=False, items=1)
    path = d / "plan.toml"
    path.write_text(path.read_text().replace('oracle="manual"', 'oracle="cmd:old"'))
    c, ran = FakeCoord(), []

    def base_world():
        world = _world(c, ran)()

        def oracle_run(argv, cwd, timeout):
            path.unlink()
            return 0, ""

        world.oracle_run = oracle_run
        return world

    t = watch.tick(d, config.load(), base_world, oracles_due=True)
    assert t.plan_changed
    assert store.read(d)["items"].get("i0", {}).get("state") != "done"


def test_report_only_pass_uses_edited_oracle(tmp_path):
    d = _setup(tmp_path, autolaunch=False, items=1)
    path = d / "plan.toml"
    path.write_text(path.read_text().replace('oracle="manual"', 'oracle="cmd:exit 1"'))
    tree = tmp_path / "tree"
    (tree / ".zamu").mkdir(parents=True)
    reports = tree / ".zamu" / "reports"
    with store.transaction(d) as doc:
        doc["items"]["i0"] = {"state": "running", "worktree": str(tree)}
    reports.write_text("2026-10-12T12:00:00+00:00 done first claim\n")
    c, ran = FakeCoord(), []

    watch.tick(d, config.load(), _world(c, ran), oracles_due=False)
    assert store.read(d)["items"]["i0"]["state"] == "review"

    path.write_text(path.read_text().replace('oracle="cmd:exit 1"', 'oracle="cmd:exit 0"'))
    with reports.open("a") as f:
        f.write("2026-10-12T12:01:00+00:00 done second claim\n")
    watch.tick(d, config.load(), _world(c, ran), oracles_due=False)

    assert store.read(d)["items"]["i0"]["state"] == "done"
    done = [e for e in store.events(d, "i0") if e["what"] == "report" and
            e.get("outcome", "").startswith("i0 done")]
    assert done[-1]["oracle"] == ["cmd:exit 0"]


def test_changed_plan_is_logged_and_pages_after_three_consecutive_aborts(tmp_path, monkeypatch):
    d = _setup(tmp_path, autolaunch=False, items=1)
    c, ran = FakeCoord(), []
    engine.attach(d, engine.World(now=lambda: T0), str(tmp_path), "pm-x")
    actual_pulse = engine.pulse
    lines = []
    monkeypatch.setattr(watch, "log", lines.append)
    monkeypatch.setattr(engine, "pulse", lambda *a, **kw: {"plan_changed": True})

    ticks = [watch.tick(d, config.load(), _world(c, ran), oracles_due=True)
             for _ in range(4)]
    assert len(lines) == 4
    assert not ticks[0].news and not ticks[1].news
    assert len(ticks[2].attention) == 1 and "plan p" in ticks[2].attention[0]
    assert not ticks[3].attention
    assert len(c.msgs) == 1

    monkeypatch.setattr(engine, "pulse", actual_pulse)
    watch.tick(d, config.load(), _world(c, ran), oracles_due=False)
    assert "plan_change_aborts" not in store.read(d).get("watch", {})
    monkeypatch.setattr(engine, "pulse", lambda *a, **kw: {"plan_changed": True})
    for _ in range(3):
        rearmed = watch.tick(d, config.load(), _world(c, ran), oracles_due=True)
    assert rearmed.attention and len(c.msgs) == 2


def test_changed_plan_alert_is_once_without_a_pm_or_with_failed_delivery(tmp_path, monkeypatch):
    d = _setup(tmp_path, autolaunch=False, items=1)
    c, ran = FakeCoord(), []
    monkeypatch.setattr(watch, "log", lambda line: None)
    monkeypatch.setattr(engine, "pulse", lambda *a, **kw: {"plan_changed": True})

    ticks = [watch.tick(d, config.load(), _world(c, ran), oracles_due=True)
             for _ in range(5)]
    assert [bool(t.attention) for t in ticks] == [False, False, True, False, False]
    assert not c.msgs

    with store.transaction(d) as doc:
        doc["watch"].pop("plan_change_aborts")
        doc["watch"].pop("plan_change_page_attempted")
    engine.attach(d, engine.World(now=lambda: T0), str(tmp_path), "pm-x")

    class FailingCoord(FakeCoord):
        def msg(self, repo, target, text):
            self.msgs.append((repo, target, text))
            return False, "unreachable"

    failing = FailingCoord()
    ticks = [watch.tick(d, config.load(), _world(failing, ran), oracles_due=True)
             for _ in range(5)]
    assert [bool(t.attention) for t in ticks] == [False, False, True, False, False]
    assert len(failing.msgs) == 1


def test_run_retries_only_changed_plan_on_next_oracle_pass(tmp_path, monkeypatch):
    d = _setup(tmp_path, autolaunch=True, items=1)
    path = d / "plan.toml"
    path.write_text(path.read_text().replace('oracle="manual"', 'oracle="cmd:old"'))
    other = config.plans_dir() / "q"
    other.mkdir()
    (other / "plan.toml").write_text('[items.x]\ntitle="Other"\nkind="external"\n'
                                      'oracle="cmd:other"\n')
    c, ran = FakeCoord(), []
    checked, due_values, forced, first_ticks, out = [], [], [], [], []

    def base_world():
        world = _world(c, ran)()

        def oracle_run(argv, cwd, timeout):
            checked.append(argv[-1])
            if argv[-1] == "old":
                path.write_text(path.read_text().replace('oracle="cmd:old"',
                                                        'oracle="cmd:new"'))
            return (1 if argv[-1] == "other" else 0), ""

        world.oracle_run = oracle_run
        return world

    actual_cycle = watch.cycle

    def observed_cycle(ref, cfg, base, due, notify=True, force_oracles=None):
        due_values.append(due)
        forced.append(set(force_oracles or ()))
        assert len(due_values) <= 2
        ticks = actual_cycle(ref, cfg, base, due, notify, force_oracles=force_oracles)
        if len(due_values) == 1:
            first_ticks.extend(ticks)
        return ticks

    monkeypatch.setattr(watch, "cycle", observed_cycle)
    assert watch.run(None, 0, 300, False, True, base_world, out.append) == 0
    assert due_values == [True, False]
    assert forced == [set(), {"p"}]
    assert first_ticks[0].plan_changed and not first_ticks[0].launched
    assert checked == ["old", "other", "new"]
    assert store.read(d)["items"]["i0"]["state"] == "done"
    assert not any(argv[:2] == ["tmux", "new-window"] for argv in ran)
    assert "i0 done" in out[0]


def test_waiting_report_reaches_pm_once_and_stays_on_board(tmp_path):
    d = _setup(tmp_path, autolaunch=False)
    plan = watch.load(d / "plan.toml", "p")
    c, ran = FakeCoord(), []
    w0 = engine.World(coord=c, now=lambda: T0, pane=lambda: "%2")
    engine.attach(d, w0, str(tmp_path), "pm-x", pane="%1")
    engine.adopt(plan, d, w0, "i0", "s1", "", "", "")
    engine.report(plan, d, w0, "i0", "waiting", "approve decision node @abc")
    assert len(c.msgs) == 1
    watch.tick(d, config.load(), _world(c, ran), oracles_due=False)
    assert len(c.msgs) == 1
    assert any("i0: waiting on the user" in a for a in
               watch.render.summary(plan, store.read(d), config.load(), T0)["attention"])
    watch.tick(d, config.load(), _world(c, ran), oracles_due=False)
    assert len(c.msgs) == 1
    engine.report(plan, d, w0, "i0", "running", "approved")
    watch.tick(d, config.load(), _world(c, ran), oracles_due=False)
    engine.report(plan, d, w0, "i0", "waiting", "approve the second node")
    watch.tick(d, config.load(), _world(c, ran), oracles_due=False)
    assert len(c.msgs) == 2 and "approve the second node" in c.msgs[-1][2]


def test_pm_waiting_report_does_not_echo_back_from_watcher(tmp_path):
    d = _setup(tmp_path, autolaunch=False, items=1)
    plan = watch.load(d / "plan.toml", "p")
    c, ran = FakeCoord(), []
    pm_world = engine.World(coord=c, now=lambda: T0, pane=lambda: "%1")
    engine.attach(d, pm_world, str(tmp_path), "pm-x", pane="%1")
    engine.adopt(plan, d, pm_world, "i0", "s1", "", "", "")
    engine.report(plan, d, pm_world, "i0", "waiting", "Daniel must choose")
    watch.tick(d, config.load(), _world(c, ran), oracles_due=False)
    assert c.msgs == []


def test_merge_queue_notifies_only_for_new_members(tmp_path):
    d = _setup(tmp_path, autolaunch=False)
    plan_file = d / "plan.toml"
    plan_file.write_text(plan_file.read_text().replace(str(tmp_path / "repos" / "r1"),
                                                  str(tmp_path / "repos" / "r0")).replace(
                                                      str(tmp_path / "repos" / "r2"),
                                                      str(tmp_path / "repos" / "r0")))
    plan = watch.load(plan_file, "p")
    c, ran = FakeCoord(), []
    pm_world = engine.World(coord=c, now=lambda: T0, pane=lambda: "%1")
    engine.attach(d, pm_world, str(tmp_path), "pm-x", pane="%1")
    for n in range(3):
        engine.adopt(plan, d, pm_world, f"i{n}", f"s{n}", "", "", "")
    for n in (0, 1):
        engine.report(plan, d, pm_world, f"i{n}", "review", f"PR {n}")
    watch.tick(d, config.load(), _world(c, ran), oracles_due=False)
    assert len(c.msgs) == 1 and "merges queue" in c.msgs[-1][2]
    engine.report(plan, d, pm_world, "i2", "review", "PR 2")
    watch.tick(d, config.load(), _world(c, ran), oracles_due=False)
    assert len(c.msgs) == 2 and "i0, i1, i2" in c.msgs[-1][2]
    engine.report(plan, d, pm_world, "i0", "running", "queued elsewhere")
    watch.tick(d, config.load(), _world(c, ran), oracles_due=False)
    assert len(c.msgs) == 2
    engine.report(plan, d, pm_world, "i0", "review", "PR 0")
    watch.tick(d, config.load(), _world(c, ran), oracles_due=False)
    assert len(c.msgs) == 3


def test_numbers_in_attention_do_not_make_it_new():
    assert watch.key("g1: waiting on Sam 15d (nag after 14d)") == \
        watch.key("g1: waiting on Sam 16d (nag after 14d)")


def test_pane_quote_is_not_part_of_news_key():
    first = 'g1: pane quiet 30m; it may be sitting at a prompt; last visible: "First line"'
    second = 'g1: pane quiet 31m; it may be sitting at a prompt; last visible: "Changed line"'
    assert watch.key(first) == watch.key(second)


def test_exit_on_news_prints_and_exits_without_messaging(tmp_path, monkeypatch):
    monkeypatch.setenv("ZAMU_MAX_WORKERS", "1")
    d = _setup(tmp_path, items=1)
    c, ran, out = FakeCoord(), [], []
    engine.attach(d, engine.World(now=lambda: T0), str(tmp_path), "pm-x")
    rc = watch.run("p", 0.01, 0.01, once=False, exit_on_news=True,
                   base_world=_world(c, ran), out=out.append)
    assert rc == 0 and "launched i0" in out[0] and c.msgs == []


def test_a_second_watcher_refuses(tmp_path):
    fd = watch._single_instance("watch-all")
    try:
        try:
            watch._single_instance("watch-all")
            raise AssertionError("second watcher started")
        except watch.AlreadyRunning:
            pass
    finally:
        os.close(fd)


def test_the_service_unit_runs_the_stable_shim(tmp_path):
    shim, shim_body, unit, body = watch.service_files(Path("/plug/zamu/1"), {"PATH": "/usr/bin"})
    assert f"ExecStart={shim} watch" in body and 'Environment="PATH=/usr/bin"' in body
    assert '"zamu@zamu"' in shim_body and "d=/plug/zamu/1" in shim_body


def test_admission_refusal_holds_launches_and_explains(tmp_path, monkeypatch):
    d = _setup(tmp_path)
    Path(os.environ["ZAMU_CONFIG"]).write_text('admission = ["headroom", "check"]\n')
    c, ran = FakeCoord(), []

    def busy_world():
        w = _world(c, ran)()
        inner = w.run
        w.run = lambda argv: ((75, "not now: cpu: tasks waited 70%", "")
                              if argv[0] == "headroom" else inner(argv))
        return w
    t = watch.tick(d, config.load(), busy_world, oracles_due=True)
    assert t.launched == []
    assert any("launches wait, the box is busy: cpu: tasks waited 70%" in a for a in t.attention)


def test_busy_box_is_one_episode_despite_reason_changes_and_elapsed_time(tmp_path):
    d = _setup(tmp_path, autolaunch=True, items=2)
    Path(os.environ["ZAMU_CONFIG"]).write_text('admission = ["headroom"]\n')
    c, ran = FakeCoord(), []
    clock = [T0]
    result = [(75, "not now: cpu: tasks waited 41%", "")]

    def world():
        w = _world(c, ran)()
        w.now = lambda: clock[0]
        inner = w.run
        w.run = lambda argv: result[0] if argv[0] == "headroom" else inner(argv)
        return w

    assert any("box is busy" in a for a in watch.tick(d, config.load(), world, False).attention)
    result[0] = (75, "not now: memory stalled 2%", "")
    assert watch.tick(d, config.load(), world, False).attention == []
    result[0] = (75, "not now: cpu: tasks waited 43%", "")
    assert watch.tick(d, config.load(), world, False).attention == []
    clock[0] += dt.timedelta(hours=1)
    assert watch.tick(d, config.load(), world, False).attention == []
    result[0] = (0, "admit", "")
    assert watch.tick(d, config.load(), world, False).launched
    plan = watch.load(d / "plan.toml", "p")
    engine.mark(plan, d, engine.World(now=lambda: clock[0]), "i0", "done", "finished")
    result[0] = (75, "not now: memory stalled 3%", "")
    assert any("box is busy" in a for a in watch.tick(d, config.load(), world, False).attention)


def test_busy_episode_rearms_when_its_board_line_disappears(tmp_path):
    d = _setup(tmp_path, items=1)
    Path(os.environ["ZAMU_CONFIG"]).write_text('admission = ["headroom"]\n')
    c, ran = FakeCoord(), []

    def world():
        w = _world(c, ran)()
        inner = w.run
        w.run = lambda argv: (75, "not now: cpu", "") if argv[0] == "headroom" else inner(argv)
        return w

    assert any("box is busy" in a for a in watch.tick(d, config.load(), world, False).attention)
    with store.transaction(d) as doc:
        doc["items"]["i0"] = {"state": "done"}
    watch.tick(d, config.load(), world, False)
    with store.transaction(d) as doc:
        doc["items"].pop("i0")
    assert any("box is busy" in a for a in watch.tick(d, config.load(), world, False).attention)


def test_busy_page_is_owed_after_failed_pm_delivery(tmp_path):
    d = _setup(tmp_path, items=1)
    cfg = config.Config(admission=("headroom",))

    class Coord(FakeCoord):
        def __init__(self):
            super().__init__()
            self.fail = True

        def msg(self, repo, target, text):
            self.msgs.append((repo, target, text))
            return (False, "PM unreachable") if self.fail else (True, "")

    c, ran = Coord(), []
    with store.transaction(d) as doc:
        doc["pm"] = {"repo": str(tmp_path), "target": "pm-x", "status": "live"}

    def world():
        w = _world(c, ran)()
        inner = w.run
        w.run = lambda argv: (75, "not now: cpu", "") if argv[0] == "headroom" else inner(argv)
        return w

    assert any("box is busy" in a for a in watch.tick(d, cfg, world, False).attention)
    assert "busy_notified_at" not in store.read(d)["watch"]
    c.fail = False
    assert any("box is busy" in a for a in watch.tick(d, cfg, world, False).attention)
    assert not any("box is busy" in a for a in watch.tick(d, cfg, world, False).attention)


def test_busy_page_requires_autolaunch_and_ready_item(tmp_path):
    d = _setup(tmp_path, autolaunch=False, items=1)
    Path(os.environ["ZAMU_CONFIG"]).write_text('admission = ["headroom"]\n')
    c, ran = FakeCoord(), []

    def world():
        w = _world(c, ran)()
        inner = w.run
        w.run = lambda argv: (75, "not now: cpu", "") if argv[0] == "headroom" else inner(argv)
        return w

    assert watch.tick(d, config.load(), world, False).attention == []
    (d / "plan.toml").write_text((d / "plan.toml").read_text().replace(
        "autolaunch = false", "autolaunch = true"))
    assert any("box is busy" in a for a in watch.tick(d, config.load(), world, False).attention)
    with store.transaction(d) as doc:
        doc["items"]["i0"] = {"state": "done"}
    assert watch.tick(d, config.load(), world, False).attention == []


def test_budget_unknown_page_requires_launch_opportunity_and_is_one_episode(tmp_path, monkeypatch):
    d = _setup(tmp_path, autolaunch=False, items=1)
    c, ran = FakeCoord(), []
    Path(os.environ["ZAMU_CONFIG"]).write_text('[budgets.claude]\nprobe = ["quota"]\n')
    verdict = [2]
    clock = [T0]
    monkeypatch.setattr(engine, "prepare", lambda *args, **kwargs: (_ for _ in ()).throw(
        engine.BusyError("late refusal")))

    def world():
        w = _world(c, ran)()
        w.now = lambda: clock[0]
        inner = w.run
        w.run = lambda argv: (verdict[0], "{}", "unreadable") if argv[0] == "quota" else inner(argv)
        return w

    assert not any("budget unknown" in a for a in watch.tick(d, config.load(), world, False).attention)
    (d / "plan.toml").write_text((d / "plan.toml").read_text().replace(
        "autolaunch = false", "autolaunch = true"))
    assert any("budget unknown" in a for a in watch.tick(d, config.load(), world, False).attention)
    original_summary = watch.render.summary

    def hidden_line(*args):
        shown = original_summary(*args)
        shown["attention"] = [a for a in shown["attention"] if "budget unknown" not in a]
        return shown

    monkeypatch.setattr(watch.render, "summary", hidden_line)
    watch.tick(d, config.load(), world, False)
    monkeypatch.setattr(watch.render, "summary", original_summary)
    assert not any("budget unknown" in a for a in watch.tick(d, config.load(), world, False).attention)
    clock[0] += dt.timedelta(minutes=11)
    assert not any("budget unknown" in a for a in watch.tick(d, config.load(), world, False).attention)
    verdict[0] = 0
    clock[0] += dt.timedelta(minutes=11)
    assert not any("budget unknown" in a for a in watch.tick(d, config.load(), world, False).attention)
    verdict[0] = 2
    clock[0] += dt.timedelta(minutes=11)
    assert any("budget unknown" in a for a in watch.tick(d, config.load(), world, False).attention)


def test_known_budget_rearms_unknown_even_if_unrelated_pm_message_fails(tmp_path, monkeypatch):
    d = _setup(tmp_path, items=1)
    cfg = config.Config(budgets={"claude": ("quota",)})
    clock = [T0]
    verdict = [2]
    monkeypatch.setattr(engine, "prepare", lambda *args, **kwargs: (_ for _ in ()).throw(
        engine.BusyError("late refusal")))

    class Coord(FakeCoord):
        def __init__(self):
            super().__init__()
            self.fail = False

        def msg(self, repo, target, text):
            self.msgs.append((repo, target, text))
            return (False, "PM unreachable") if self.fail else (True, "")

    c, ran = Coord(), []
    with store.transaction(d) as doc:
        doc["pm"] = {"repo": str(tmp_path), "target": "pm-x", "status": "live"}

    def world():
        w = _world(c, ran)()
        w.now = lambda: clock[0]
        inner = w.run
        w.run = lambda argv: (verdict[0], "{}", "unreadable") if argv[0] == "quota" else inner(argv)
        return w

    assert any("budget unknown" in a for a in watch.tick(d, cfg, world, False).attention)
    assert store.read(d)["watch"]["budget_unknown_told"] == ["claude"]
    clock[0] += dt.timedelta(minutes=11)
    verdict[0] = 0
    c.fail = True
    with store.transaction(d) as doc:
        doc["items"]["i0"]["report_file_errors"] = ["unrelated failure"]
    assert any("unrelated failure" in a for a in watch.tick(d, cfg, world, False).attention)
    assert "budget_unknown_told" not in store.read(d)["watch"]
    clock[0] += dt.timedelta(minutes=11)
    verdict[0] = 2
    c.fail = False
    with store.transaction(d) as doc:
        doc["items"]["i0"].pop("report_file_errors")
    assert any("budget unknown" in a for a in watch.tick(d, cfg, world, False).attention)


def test_unknown_budget_pages_when_a_real_launch_used_that_engine(tmp_path):
    d = _setup(tmp_path, items=1)
    cfg = config.Config(budgets={"claude": ("quota",)})
    c, ran = FakeCoord(), []

    def world():
        w = _world(c, ran)()
        inner = w.run
        w.run = lambda argv: (2, "{}", "unreadable") if argv[0] == "quota" else inner(argv)
        return w

    t = watch.tick(d, cfg, world, False)
    assert t.launched and any("claude budget unknown" in a for a in t.attention)


def test_unknown_budget_page_uses_the_pulse_reading_even_if_file_changes(tmp_path):
    d = _setup(tmp_path, items=1)
    cfg = config.Config(budgets={"claude": ("quota",)})
    c, ran = FakeCoord(), []

    def world():
        w = _world(c, ran)()
        inner = w.run
        w.run = lambda argv: (2, "{}", "unreadable") if argv[0] == "quota" else inner(argv)
        return w

    t = watch.tick(d, cfg, world, False, notify=False, launch=False, finish=False)
    assert t.budget_readings["claude"]["verdict"] == "unknown"
    (config.home() / "budgets.json").write_text(json.dumps({
        "claude": {"verdict": "admit", "data": {}, "at": T0.isoformat()}}))
    plan = watch.load(d / "plan.toml", "p")
    watch.finish_tick(t, plan, d, cfg, world(), notify=False)
    assert any("claude budget unknown" in a for a in t.attention)


def test_budget_wait_page_uses_episode_not_changing_figure(tmp_path, monkeypatch):
    d = _setup(tmp_path, items=1)
    cfg = config.Config(budgets={"claude": ("quota",)}, escalate="none",
                        budget_ask_minutes=1)
    c, ran = FakeCoord(), []
    clock = [T0]
    verdict = [75]
    figure = ["46%"]
    monkeypatch.setattr(engine, "prepare", lambda *args, **kwargs: (_ for _ in ()).throw(
        engine.BusyError("late refusal")))

    def world():
        w = _world(c, ran)()
        w.now = lambda: clock[0]
        inner = w.run
        w.run = lambda argv: (verdict[0], json.dumps({"figure": figure[0]}), "") \
            if argv[0] == "quota" else inner(argv)
        return w

    assert not any("waits for engine budget" in a for a in watch.tick(d, cfg, world, False).attention)
    clock[0] += dt.timedelta(minutes=2)
    assert any("waits for engine budget" in a for a in watch.tick(d, cfg, world, False).attention)
    figure[0] = "47%"
    clock[0] += dt.timedelta(minutes=11)
    assert not any("waits for engine budget" in a for a in watch.tick(d, cfg, world, False).attention)
    verdict[0] = 0
    clock[0] += dt.timedelta(minutes=11)
    watch.tick(d, cfg, world, False)
    verdict[0] = 75
    clock[0] += dt.timedelta(minutes=11)
    watch.tick(d, cfg, world, False)
    clock[0] += dt.timedelta(minutes=2)
    assert any("waits for engine budget" in a for a in watch.tick(d, cfg, world, False).attention)


def test_owed_budget_page_waits_for_slot_and_retries_after_failed_delivery(tmp_path):
    d = _setup(tmp_path, items=2)
    cfg = config.Config(max_workers=1, budgets={"claude": ("quota",)},
                        escalate="none", budget_ask_minutes=1)
    clock = [T0]

    class Coord(FakeCoord):
        def __init__(self):
            super().__init__()
            self.fail_page = True

        def msg(self, repo, target, text):
            self.msgs.append((repo, target, text))
            if self.fail_page and "waits for engine budget" in text:
                return False, "PM unreachable"
            return True, ""

    c, ran = Coord(), []
    with store.transaction(d) as doc:
        doc["pm"] = {"repo": str(tmp_path), "target": "pm-x", "status": "live"}

    def world():
        w = _world(c, ran)()
        w.now = lambda: clock[0]
        inner = w.run
        w.run = lambda argv: (75, '{"figure":"spent"}', "") if argv[0] == "quota" else inner(argv)
        return w

    watch.tick(d, cfg, world, False)
    clock[0] += dt.timedelta(minutes=2)
    assert any("waits for engine budget" in a for a in watch.tick(d, cfg, world, False).attention)
    assert "budget_page_episode" not in store.read(d)["watch"]
    with store.transaction(d) as doc:
        doc["items"]["i0"] = {"state": "running", "worker": "live", "engine": "claude",
                              "wid": "w1"}
    c.fail_page = False
    assert not any("waits for engine budget" in a for a in watch.tick(d, cfg, world, False).attention)
    with store.transaction(d) as doc:
        doc["items"]["i0"] = {"state": "done"}
    assert any("waits for engine budget" in a for a in watch.tick(d, cfg, world, False).attention)


def test_budget_page_migrates_the_old_notified_key(tmp_path):
    d = _setup(tmp_path, items=1)
    cfg = config.Config(budgets={"claude": ("quota",)}, escalate="none",
                        budget_ask_minutes=1)
    clock = [T0]
    c, ran = FakeCoord(), []

    def world():
        w = _world(c, ran)()
        w.now = lambda: clock[0]
        inner = w.run
        w.run = lambda argv: (75, '{"figure":"spent"}', "") if argv[0] == "quota" else inner(argv)
        return w

    watch.tick(d, cfg, world, False)
    clock[0] += dt.timedelta(minutes=2)
    t = watch.tick(d, cfg, world, False, launch=False, finish=False)
    line = store.read(d)["budget_episode"]["line"]
    with store.transaction(d) as doc:
        doc["watch"]["notified"] = [watch.key(line)]
    plan = watch.load(d / "plan.toml", "p")
    watch.finish_tick(t, plan, d, cfg, world(), notify=False)
    assert not any("waits for engine budget" in a for a in t.attention)
    assert store.read(d)["watch"]["budget_page_episode"] == 0


def test_busy_page_waits_for_plan_admit_hold_to_end(tmp_path):
    d = _setup(tmp_path, items=1)
    (d / "plan.toml").write_text((d / "plan.toml").read_text().replace(
        "autolaunch = true", 'autolaunch = true\nadmit = ["plan-hook"]'))
    Path(os.environ["ZAMU_CONFIG"]).write_text('admission = ["headroom"]\n')
    c, ran = FakeCoord(), []
    held = [True]

    def world():
        w = _world(c, ran)()
        w.admit_run = lambda argv, cwd, timeout, env: (75 if held[0] else 0, '{"reason":"hours"}', "")
        inner = w.run
        w.run = lambda argv: (75, "not now: cpu", "") if argv[0] == "headroom" else inner(argv)
        return w

    assert not any("box is busy" in a for a in watch.tick(d, config.load(), world, False).attention)
    held[0] = False
    assert any("box is busy" in a for a in watch.tick(d, config.load(), world, False).attention)


def test_no_busy_or_budget_page_when_only_build_waits_on_an_ask(tmp_path):
    d = _setup(tmp_path, items=1)
    p = d / "plan.toml"
    p.write_text(p.read_text().replace("[items.i0]\n", '[items.i0]\ndepends_on=["ask"]\n')
                 + '[items.ask]\ntitle="Choose"\nkind="decision"\nquestion="Proceed?"\n')
    Path(os.environ["ZAMU_CONFIG"]).write_text(
        'admission = ["headroom"]\n[budgets.claude]\nprobe = ["quota"]\n')
    c, ran = FakeCoord(), []

    def world():
        w = _world(c, ran)()
        inner = w.run
        w.run = lambda argv: (75, "not now: cpu", "") if argv[0] == "headroom" else \
            (2, "{}", "unreadable") if argv[0] == "quota" else inner(argv)
        return w

    t = watch.tick(d, config.load(), world, False)
    assert not any("box is busy" in a or "budget unknown" in a for a in t.attention)
    plan = watch.load(p, "p")
    assert "claude budget unknown" in watch.render.board(plan, store.read(d), config.load(), T0)


def test_new_plan_admit_hold_prevents_due_budget_ask_in_same_tick(tmp_path):
    d = _setup(tmp_path, items=1)
    cfg = config.Config(budgets={"claude": ("quota",)}, escalate="none",
                        budget_ask_minutes=1)
    c, ran = FakeCoord(), []
    clock = [T0]
    held = [True]

    def world():
        w = _world(c, ran)()
        w.now = lambda: clock[0]
        w.admit_run = lambda argv, cwd, timeout, env: (
            75 if held[0] else 0, '{"reason":"hours"}', "")
        inner = w.run
        w.run = lambda argv: (75, '{"figure":"spent"}', "") if argv[0] == "quota" else inner(argv)
        return w

    watch.tick(d, cfg, world, False)
    clock[0] += dt.timedelta(minutes=2)
    p = d / "plan.toml"
    p.write_text(p.read_text().replace("autolaunch = true", 'autolaunch = true\nadmit = ["plan-hook"]'))
    assert not any("waits for engine budget" in a for a in watch.tick(d, cfg, world, False).attention)
    assert not store.read(d)["budget_episode"].get("ask")
    held[0] = False
    assert any("waits for engine budget" in a for a in watch.tick(d, cfg, world, False).attention)


def test_failed_budget_escalation_page_survives_pause_and_retry(tmp_path):
    d = _setup(tmp_path, items=1)
    cfg = config.Config(budgets={"claude": ("quota",)}, budget_ask_minutes=1)
    clock = [T0]

    class Coord(FakeCoord):
        def __init__(self):
            super().__init__()
            self.asks = 0
            self.fail_page = True

        def ask_add(self, repo, tag, kind, text, depends_on=()):
            self.asks += 1
            return (False, "queue unavailable") if self.asks == 1 else (True, "filed")

        def msg(self, repo, target, text):
            self.msgs.append((repo, target, text))
            if self.fail_page and "budget escalation failed" in text:
                return False, "PM unreachable"
            return True, ""

    c, ran = Coord(), []
    with store.transaction(d) as doc:
        doc["pm"] = {"repo": str(tmp_path), "target": "pm-x", "status": "live"}

    def world():
        w = _world(c, ran)()
        w.now = lambda: clock[0]
        inner = w.run
        w.run = lambda argv: (75, '{"figure":"spent"}', "") if argv[0] == "quota" else inner(argv)
        return w

    watch.tick(d, cfg, world, False)
    clock[0] += dt.timedelta(minutes=2)
    failed = watch.tick(d, cfg, world, False)
    assert any("budget escalation failed" in a for a in failed.attention)
    assert store.read(d)["budget_episode"]["error"] == "queue unavailable"
    p = d / "plan.toml"
    p.write_text(p.read_text().replace("autolaunch = true", "autolaunch = false"))
    c.fail_page = False
    owed = watch.tick(d, cfg, world, False)
    assert any("budget escalation failed" in a for a in owed.attention)
    assert "budget escalation failed" in c.msgs[-1][2]
    p.write_text(p.read_text().replace("autolaunch = false", "autolaunch = true"))
    recovered = watch.tick(d, cfg, world, False)
    assert c.asks == 2
    assert not store.read(d)["budget_episode"].get("error")
    assert not any("budget escalation failed" in a for a in recovered.attention)


def test_busy_box_is_not_news_without_a_free_slot(tmp_path, monkeypatch):
    monkeypatch.setenv("ZAMU_MAX_WORKERS", "1")
    d = _setup(tmp_path, autolaunch=True, items=2)
    plan = watch.load(d / "plan.toml", "p")
    engine.adopt(plan, d, engine.World(now=lambda: T0), "i0", "s1", "%1", "", "")
    Path(os.environ["ZAMU_CONFIG"]).write_text('admission = ["headroom"]\n')
    c, ran, checks = FakeCoord(), [], []

    def world():
        w = _world(c, ran)()
        inner = w.run
        def run(argv):
            if argv[0] == "headroom":
                checks.append(1)
                return 75, "not now: cpu", ""
            return inner(argv)
        w.run = run
        return w

    assert watch.tick(d, config.load(), world, False).attention == []
    assert checks == []


def test_busy_page_requires_a_free_engine_slot(tmp_path):
    d = _setup(tmp_path, items=2)
    plan = watch.load(d / "plan.toml", "p")
    engine.adopt(plan, d, engine.World(now=lambda: T0), "i0", "s1", "%1", "", "")
    cfg = config.Config(admission=("headroom",), max_workers=3, engine_caps={"claude": 1})
    c, ran = FakeCoord(), []

    def world():
        w = _world(c, ran)()
        inner = w.run
        w.run = lambda argv: (75, "not now: cpu", "") if argv[0] == "headroom" else inner(argv)
        return w

    assert not any("box is busy" in a for a in watch.tick(d, cfg, world, False).attention)


def test_successful_launch_rearms_busy_episode_after_pulse_said_busy(tmp_path, monkeypatch):
    monkeypatch.setenv("ZAMU_MAX_WORKERS", "1")
    d = _setup(tmp_path, autolaunch=True, items=2)
    plan = watch.load(d / "plan.toml", "p")
    Path(os.environ["ZAMU_CONFIG"]).write_text('admission = ["headroom"]\n')
    c, ran = FakeCoord(), []
    clock = [T0]
    readings = [75, 75, 75, 0, 0, 75, 75]

    def world():
        w = _world(c, ran)()
        w.now = lambda: clock[0]
        inner = w.run
        def run(argv):
            if argv[0] == "headroom":
                return (75, "not now: cpu", "") if readings.pop(0) == 75 else (0, "yes", "")
            return inner(argv)
        w.run = run
        return w

    assert any("box is busy" in a for a in watch.tick(d, config.load(), world, False).attention)
    clock[0] += dt.timedelta(minutes=5)
    assert watch.tick(d, config.load(), world, False).launched[0].startswith("i0")
    engine.mark(plan, d, engine.World(now=lambda: clock[0]), "i0", "done", "finished")
    clock[0] += dt.timedelta(minutes=15)
    assert any("box is busy" in a for a in watch.tick(d, config.load(), world, False).attention)
    assert readings == []


def test_a_late_busy_read_does_not_wake_the_pm_as_a_launch_error(tmp_path):
    d = _setup(tmp_path, autolaunch=True, items=1)
    Path(os.environ["ZAMU_CONFIG"]).write_text('admission = ["headroom"]\n')
    c, ran, reads = FakeCoord(), [], []

    def world():
        w = _world(c, ran)()
        inner = w.run
        def run(argv):
            if argv[0] == "headroom":
                reads.append(1)
                return (75, "not now: cpu", "") if len(reads) % 3 == 0 else (0, "yes", "")
            return inner(argv)
        w.run = run
        return w

    first = watch.tick(d, config.load(), world, False)
    assert len(reads) == 3  # pulse and ready_to_fill admit; prepare gets the late busy read
    assert first.launched == [] and first.errors == []
    assert not first.news
    assert c.msgs == []


def test_admission_admits_one_launch_per_tick(tmp_path, monkeypatch):
    d = _setup(tmp_path)
    Path(os.environ["ZAMU_CONFIG"]).write_text('admission = "headroom check"\n')
    c, ran = FakeCoord(), []

    def ok_world():
        w = _world(c, ran)()
        inner = w.run
        w.run = lambda argv: (0, "admit", "") if argv[0] == "headroom" else inner(argv)
        return w
    assert len(watch.tick(d, config.load(), ok_world, oracles_due=True).launched) == 1
    assert len(watch.tick(d, config.load(), ok_world, oracles_due=False).launched) == 1


def test_an_admission_command_that_cannot_run_falls_back_to_the_count(tmp_path):
    d = _setup(tmp_path)
    Path(os.environ["ZAMU_CONFIG"]).write_text('admission = ["no-such-headroom"]\n')
    c, ran = FakeCoord(), []

    def broken():
        w = _world(c, ran)()
        inner = w.run

        def run(argv):
            if argv[0] == "no-such-headroom":
                raise FileNotFoundError(argv[0])
            return inner(argv)
        w.run = run
        return w
    t = watch.tick(d, config.load(), broken, oracles_due=True)
    assert len(t.launched) == 3  # unreadable admission falls back to the count cap
    assert any("admission unknown, count cap only" in a for a in t.attention)


def _other_plan(tmp_path, name, count=1):
    d = config.plans_dir() / name
    d.mkdir(parents=True)
    body = '[plan]\nautolaunch = true\n'
    for n in range(count):
        make_repo(tmp_path, f'{name}{n}')
        body += (f'[items.i{n}]\ntitle="Item {n}"\nkind="build"\n'
                 f'repo="{tmp_path / "repos" / f"{name}{n}"}"\noracle="manual"\n')
    (d / 'plan.toml').write_text(body)
    return d


def test_watch_fills_three_plans_in_priority_order(tmp_path):
    low = _other_plan(tmp_path, 'low')
    middle = _other_plan(tmp_path, 'middle')
    high = _other_plan(tmp_path, 'high')
    cfg = config.Config(max_workers=2, priority={'high': 9, 'middle': 4})
    ticks = watch.cycle(None, cfg, _world(FakeCoord(), []), False, notify=False)
    assert {t.plan for t in ticks if t.launched} == {'high', 'middle'}
    assert not store.read(low)['items'].get('i0', {}).get('state')
    assert store.read(high)['items']['i0']['state'] == 'running'
    assert store.read(middle)['items']['i0']['state'] == 'running'


def test_cycle_reuses_process_and_pane_probes_across_plans(tmp_path):
    first = _other_plan(tmp_path, 'first')
    second = _other_plan(tmp_path, 'second')
    with store.transaction(first) as doc:
        doc.setdefault('workers', {})['w1'] = {'worker': 'live', 'pane': '%91',
                                               'session': 'session-1', 'items': ['i0']}
    for d in (first, second):
        with store.transaction(d) as doc:
            doc['pm'] = {'repo': str(tmp_path), 'target': 'pm-x', 'status': 'live'}
    scans, panes = [], []

    class CountingCoord(Coord):
        def __init__(self):
            super().__init__()
            self.boards = []

        def board(self, repo):
            self.boards.append(repo)
            return []

    coord = CountingCoord()

    def world():
        w = _world(coord, [])()
        w.scan = lambda: scans.append(1) or []
        w.pane_has_session = lambda pane, sid: panes.append((pane, sid)) or True
        w.pane_pid = lambda pane: 91
        return w

    cfg = config.Config(max_workers=0, escalate='none')
    watch.cycle(None, cfg, world, False, notify=False)
    assert len(scans) == 1
    assert panes == [('%91', 'session-1')]
    assert len(coord.boards) == len(set(coord.boards))
    prior_boards = len(coord.boards)
    watch.cycle(None, cfg, world, True, notify=False)
    assert len(scans) == 2
    assert len(coord.boards) == 2 * prior_boards


def test_busy_page_goes_only_to_plan_that_would_win_the_one_slot(tmp_path):
    _other_plan(tmp_path, 'low')
    _other_plan(tmp_path, 'high')
    cfg = config.Config(max_workers=1, priority={'high': 10}, admission=('headroom',))
    c, ran = FakeCoord(), []

    def world():
        w = _world(c, ran)()
        inner = w.run
        w.run = lambda argv: (75, 'not now: cpu', '') if argv[0] == 'headroom' else inner(argv)
        return w

    ticks = watch.cycle(None, cfg, world, False, notify=False)
    assert [t.plan for t in ticks if any('box is busy' in a for a in t.attention)] == ['high']


def test_busy_page_suppressed_when_another_plan_holds_the_only_slot(tmp_path):
    running = _other_plan(tmp_path, 'running')
    _other_plan(tmp_path, 'ready')
    with store.transaction(running) as doc:
        doc['items']['i0'] = {'state': 'running', 'worker': 'live', 'engine': 'claude',
                              'wid': 'running-worker'}
    cfg = config.Config(max_workers=1, admission=('headroom',))
    c, ran, checks = FakeCoord(), [], []

    def world():
        w = _world(c, ran)()
        inner = w.run
        def run(argv):
            if argv[0] == 'headroom':
                checks.append(1)
                return 75, 'not now: cpu', ''
            return inner(argv)
        w.run = run
        return w

    ticks = watch.cycle(None, cfg, world, False, notify=False)
    assert all(not any('box is busy' in a for a in t.attention) for t in ticks)
    assert checks == []


def test_reserve_beats_higher_priority_and_never_preempts(tmp_path):
    high = _other_plan(tmp_path, 'high', 2)
    reserved = _other_plan(tmp_path, 'reserved')
    cfg = config.Config(max_workers=2, priority={'high': 10}, reserve={'reserved': 1})
    watch.cycle(None, cfg, _world(FakeCoord(), []), False, notify=False)
    assert store.read(reserved)['items']['i0']['state'] == 'running'
    assert sum(r.get('state') == 'running' for r in store.read(high)['items'].values()) == 1
    # A later priority change does not displace either running worker.
    changed = config.Config(max_workers=2, priority={'reserved': 100}, reserve={'reserved': 2})
    watch.cycle(None, changed, _world(FakeCoord(), []), False, notify=False)
    assert sum(r.get('state') == 'running' for r in store.read(high)['items'].values()) == 1
    assert store.read(reserved)['items']['i0']['state'] == 'running'


def test_equal_priority_uses_oldest_ready_item(tmp_path):
    older = _other_plan(tmp_path, 'zolder')
    newer = _other_plan(tmp_path, 'anewer')
    with store.transaction(older) as doc:
        doc['items'].setdefault('i0', {})['ready_since'] = (T0 - dt.timedelta(days=1)).isoformat()
    with store.transaction(newer) as doc:
        doc['items'].setdefault('i0', {})['ready_since'] = T0.isoformat()
    ticks = watch.cycle(None, config.Config(max_workers=1), _world(FakeCoord(), []), False, notify=False)
    assert [t.plan for t in ticks if t.launched] == ['zolder']


def test_board_names_plan_that_took_priority_slot(tmp_path):
    from zamu import render
    low = _other_plan(tmp_path, 'low')
    _other_plan(tmp_path, 'high')
    cfg = config.Config(max_workers=1, priority={'high': 10})
    watch.cycle(None, cfg, _world(FakeCoord(), []), False, notify=False)
    board = render.board(watch.load(low / 'plan.toml', 'low'), store.read(low), cfg, T0)
    assert 'i0 (ready, waits for slot taken by higher-priority plan high)' in board


def test_priority_wait_is_hidden_when_engine_or_budget_also_blocks(tmp_path, monkeypatch):
    from zamu import render
    low = _other_plan(tmp_path, 'low')
    _other_plan(tmp_path, 'high')
    cfg = config.Config(max_workers=1, priority={'high': 10})
    watch.cycle(None, cfg, _world(FakeCoord(), []), False, notify=False)
    plan, doc = watch.load(low / 'plan.toml', 'low'), store.read(low)

    monkeypatch.setattr(engine, '_choose', lambda *_args: (None, 'claude: cap 1 reached'))
    board = render.board(plan, doc, cfg, T0)
    assert 'i0 (ready, waits for engine: claude: cap 1 reached)' in board
    assert 'slot taken by higher-priority plan' not in board

    budget_cfg = config.Config(max_workers=1, priority={'high': 10},
                               budgets={'claude': ('probe',)})
    monkeypatch.setattr(render.budgets, 'read', lambda: {'claude': {'verdict': 'not-now', 'data': {}}})
    board = render.board(plan, doc, budget_cfg, T0)
    assert 'i0 (ready, waits for budget (claude))' in board
    assert 'slot taken by higher-priority plan' not in board


def test_priority_wait_uses_plan_specific_cap(tmp_path):
    low = _other_plan(tmp_path, 'low', 2)
    high = _other_plan(tmp_path, 'high')
    (low / 'plan.toml').write_text((low / 'plan.toml').read_text().replace(
        '[plan]\n', '[plan]\nmax_workers = 1\n'))
    with store.transaction(low) as doc:
        doc['items']['i0'] = {'state': 'running', 'engine': 'claude', 'wid': 'low-worker'}
    with store.transaction(high) as doc:
        doc['items']['i0'] = {'state': 'running', 'engine': 'claude', 'wid': 'high-worker'}
    cfg = config.Config(max_workers=3, priority={'high': 10})
    watch.cycle(None, cfg, _world(FakeCoord(), []), False, notify=False)
    assert store.read(low)['priority_wait'] == {'i1': 'high'}


def test_cross_plan_fill_respects_max_workers_with_more_candidates(tmp_path):
    first = _other_plan(tmp_path, 'first', 2)
    second = _other_plan(tmp_path, 'second', 2)
    cfg = config.Config(max_workers=1)
    c, ran = FakeCoord(), []
    # The global scheduler can see several candidates even though only one fits.
    plan = watch.load(first / 'plan.toml', 'first')
    assert len(engine.ready_to_fill(plan, first, cfg, _world(c, ran)(), all_candidates=True)) == 2
    ticks = watch.cycle(None, cfg, _world(c, ran), False, notify=False)
    assert sum(len(t.launched) for t in ticks) == 1
    assert sum(r.get('state') == 'running' for d in (first, second)
               for r in store.read(d)['items'].values()) == 1
    assert len([a for a in ran if a[:2] == ['tmux', 'new-window']]) == 1


def test_all_plan_priority_includes_parked_workers_ready_to_resume(tmp_path):
    parked = _other_plan(tmp_path, 'parked')
    ready = _other_plan(tmp_path, 'ready')
    repo = tmp_path / 'repos' / 'parked0'
    tree = repo / '.worktrees' / 'i0'
    tree.mkdir(parents=True)
    with store.transaction(parked) as doc:
        doc['items']['i0'] = {
            'state': 'parked', 'engine': 'claude', 'session': 'sid', 'worktree': str(tree),
            'parked': {'at': T0.isoformat(), 'session': 'sid', 'asks': ['Q-1234'],
                       'asks_seen': ['Q-1234'], 'prior_state': 'running'},
        }
    c, ran = FakeCoord(), []
    c.open_asks = lambda _repo: set()
    cfg = config.Config(max_workers=1, priority={'parked': 10})
    ticks = watch.cycle(None, cfg, _world(c, ran), False, notify=False)
    assert [t.plan for t in ticks if t.launched] == ['parked']
    assert store.read(parked)['items']['i0']['state'] == 'running'
    assert store.read(ready)['items']['i0'].get('state') != 'running'
