"""A live pane whose presence record was swept needs registration, not a restart."""

from __future__ import annotations

import datetime as dt
import argparse
import json
import shlex

import pytest

from zamu import engine, render, store
from zamu.config import Config
from zamu.coord import Coord
from zamu.plan import parse
from zamu.procs import Proc
from test_worker_retire import setup_worker

NOW = dt.datetime(2026, 12, 6, tzinfo=dt.timezone.utc)


class MissingCoord(Coord):
    def __init__(self):
        super().__init__()
        self.sessions: set[str] | None = set()
        self.asks: list[str] = []
        self.dissolved: list[str] = []

    def live_sessions(self, repo):
        return self.sessions

    def live_target(self, repo, target):
        return None if self.sessions is None else target in self.sessions

    def ask_add(self, repo, tag, kind, text, depends_on=()):
        self.asks.append(text)
        return True, "filed"

    def ask_dissolve(self, repo, tag):
        self.dissolved.append(tag)
        return True, f"dissolved {tag}"


def _plan(tmp_path):
    return parse('[plan]\nname="p"\n[items.a]\ntitle="A"\nkind="build"\n'
                 f'repo="{tmp_path}"\noracle="manual"\n', tmp_path / "plan.toml")


def _world(coord, pane="%7", command="codex --no-daemon", pid=1234,
           at=NOW + dt.timedelta(minutes=10)):
    return engine.World(
        coord=coord, now=lambda: at, pane_pid=lambda p: 100 if p == pane else None,
        scan=lambda: [Proc(100, 1, "/repo", 0, 1, "bash"),
                      Proc(pid, 100, "/repo", 0, 1, command)],
        pane_has_session=lambda p, s: s in command,
    )


def test_live_worker_missing_from_registry_gets_repair_attention(tmp_path):
    plan, coord = _plan(tmp_path), MissingCoord()
    engine.adopt(plan, tmp_path, engine.World(now=lambda: NOW), "a", "worker-sid", "%7",
                 str(tmp_path), "")
    with store.transaction(tmp_path) as doc:
        doc["items"]["a"]["engine"] = "codex"
        doc["workers"]["a"]["engine"] = "codex"
        doc["workers"]["a"]["coord_pid"] = 1234
        doc["workers"]["a"]["coord_start"] = "proc:1"
    world = _world(coord)

    engine.pulse(plan, tmp_path, Config(), world, oracles_due=False)
    doc = store.read(tmp_path)
    assert doc["items"]["a"]["worker"] == "live"
    line = next(a for a in render.summary(plan, doc, Config(), NOW)["attention"]
                if a.startswith("worker a:"))
    assert "worker a" in line
    command = doc["workers"]["a"]["registry_loss"]
    assert f"--repo {tmp_path}" in command
    assert "--session worker-sid --pane %7 --engine codex --pid 1234" in command
    assert len(line) <= 220
    assert not any("worker gone" in a for a in render.summary(plan, doc, Config(), NOW)["attention"])
    assert engine._idle_worker_status(plan, doc["workers"]["a"], world, NOW) == "live"
    with pytest.raises(engine.EngineError, match="missing from session-coord"):
        engine.assign(plan, tmp_path, world, "a", "a")

    coord.sessions = None
    engine.pulse(plan, tmp_path, Config(), world, oracles_due=False)
    assert store.read(tmp_path)["workers"]["a"]["registry_loss"]

    coord.sessions = {"worker-sid"}
    engine.pulse(plan, tmp_path, Config(), world, oracles_due=False)
    assert not any("missing from session-coord" in a for a in
                   render.summary(plan, store.read(tmp_path), Config(), NOW)["attention"])


def test_live_pm_missing_from_registry_does_not_file_dead_pm_ask(tmp_path):
    plan, coord = _plan(tmp_path), MissingCoord()
    engine.attach(tmp_path, engine.World(now=lambda: NOW), str(tmp_path), "pm-sid", "%7")
    with store.transaction(tmp_path) as doc:
        doc["items"]["a"] = {"state": "running", "worker": "live"}
        doc["pm"]["session"] = "pm-sid"
    world = _world(coord, command="claude --session-id pm-sid", pid=5678)

    changes = engine.check_pm(plan, tmp_path, Config(), world)
    doc = store.read(tmp_path)
    assert doc["pm"]["status"] == "live"
    assert not doc["pm"].get("dead_ask")
    assert coord.asks == []
    assert any("--session pm-sid --pane %7 --engine claude --pid 5678" in a for a in changes)
    assert any(a.startswith("PM pm-sid:") for a in
               render.summary(plan, doc, Config(), NOW)["attention"])

    coord.sessions = None
    engine.check_pm(plan, tmp_path, Config(), world)
    assert store.read(tmp_path)["pm"]["registry_loss"]

    coord.sessions = {"pm-sid"}
    engine.check_pm(plan, tmp_path, Config(), world)
    assert "registry_loss" not in store.read(tmp_path)["pm"]


def test_empty_pane_is_not_mistaken_for_registry_loss(tmp_path):
    plan, coord = _plan(tmp_path), MissingCoord()
    engine.attach(tmp_path, engine.World(now=lambda: NOW), str(tmp_path), "pm-sid", "%7")
    with store.transaction(tmp_path) as doc:
        doc["items"]["a"] = {"state": "running", "worker": "live"}
    world = engine.World(coord=coord, now=lambda: NOW, pane_pid=lambda pane: 100,
                         scan=lambda: [Proc(100, 1, "/repo", 0, 1, "bash")])
    engine.check_pm(plan, tmp_path, Config(), world)
    assert store.read(tmp_path)["pm"]["status"] == "dead"
    assert "registry_loss" not in store.read(tmp_path)["pm"]
    assert len(coord.asks) == 1


def test_pm_title_uses_real_session_id_in_repair_command(tmp_path):
    plan = _plan(tmp_path)
    rows = [{"title": "pm-name", "pane": "%7", "session_id": "real-session-id",
             "claude_pid": 5678, "pid_started": "proc:1"}]
    parser = argparse.ArgumentParser()
    for flag in ("--repo", "--session", "--name", "--pane", "--window", "--pid", "--engine",
                 "--cwd", "--charter"):
        parser.add_argument(flag)

    def run(argv):
        if argv[1] == "board":
            return 0, json.dumps(rows), ""
        assert argv[1] == "register"
        args = parser.parse_args(argv[2:])
        rows[:] = [{"title": args.name or "", "pane": args.pane,
                    "session_id": args.session, "claude_pid": int(args.pid),
                    "pid_started": "proc:1"}]
        return 0, "registered", ""

    coord = Coord(run=run, binary="/opt/session-coord/bin/session-coord")
    engine.attach(tmp_path, engine.World(now=lambda: NOW), str(tmp_path), "pm-name", "%7")
    world = _world(coord, command="claude -n pm-name", pid=5678)

    engine.check_pm(plan, tmp_path, Config(), world)
    assert store.read(tmp_path)["pm"]["session"] == "real-session-id"
    rows.clear()
    engine.check_pm(plan, tmp_path, Config(), world)
    command = store.read(tmp_path)["pm"]["registry_loss"]
    assert command.startswith(coord.binary + " register ")
    assert "--session real-session-id --pane %7" in command
    assert "--name pm-name" in command
    run(shlex.split(command))
    assert coord.live_target(str(tmp_path), "pm-name") is True


def test_reused_pane_and_pid_do_not_claim_old_session(tmp_path):
    coord = MissingCoord()
    replacement = _world(coord, command="codex --no-daemon", pid=9876)
    assert not engine._registry_loss(str(tmp_path), "old-sid", "%7", "codex", False,
                                     replacement, 1234, "proc:1")
    reused_pid = _world(coord, command="codex --no-daemon", pid=1234)
    reused_pid.scan = lambda: [Proc(100, 1, "/repo", 0, 1, "bash"),
                               Proc(1234, 100, "/repo", 0, 2, "codex --no-daemon")]
    assert not engine._registry_loss(str(tmp_path), "old-sid", "%7", "codex", False,
                                     reused_pid, 1234, "proc:1")


@pytest.mark.parametrize("engine_name,command,pid", [
    ("codex", "codex --no-daemon", 1234),
    ("claude", "claude --session-id worker-sid", 5678),
])
def test_worker_captures_real_board_identity_before_loss(tmp_path, engine_name, command, pid):
    plan = _plan(tmp_path)
    rows = [{"session_id": "worker-sid", "pane": "%7", "claude_pid": pid,
             "pid_started": "proc:1"}]
    coord = Coord(run=lambda argv: (0, json.dumps(rows), ""))
    engine.adopt(plan, tmp_path, engine.World(now=lambda: NOW), "a", "worker-sid", "%7",
                 str(tmp_path), "", engine=engine_name)
    world = _world(coord, command=command, pid=pid)

    engine.pulse(plan, tmp_path, Config(), world, oracles_due=False)
    worker = store.read(tmp_path)["workers"]["a"]
    assert (worker["coord_pid"], worker["coord_start"]) == (pid, "proc:1")
    rows.clear()
    engine.pulse(plan, tmp_path, Config(), world, oracles_due=False)
    assert f"--engine {engine_name} --pid {pid}" in store.read(tmp_path)["workers"]["a"]["registry_loss"]


def test_missing_fingerprint_requires_token_in_engine_process(tmp_path):
    plan = _plan(tmp_path)
    rows = [{"session_id": "worker-sid", "pane": "%7", "claude_pid": 1234}]
    coord = Coord(run=lambda argv: (0, json.dumps(rows), ""))
    engine.adopt(plan, tmp_path, engine.World(now=lambda: NOW), "a", "worker-sid", "%7",
                 str(tmp_path), "", engine="codex")
    plain = _world(coord)
    engine.pulse(plan, tmp_path, Config(), plain, oracles_due=False)
    rows.clear()
    engine.pulse(plan, tmp_path, Config(), plain, oracles_due=False)
    assert "registry_loss" not in store.read(tmp_path)["workers"]["a"]

    with_token = _world(coord, command="codex --session worker-sid")
    engine.pulse(plan, tmp_path, Config(), with_token, oracles_due=False)
    assert "registry_loss" in store.read(tmp_path)["workers"]["a"]


def test_node_launcher_and_empty_command_line(tmp_path):
    coord = MissingCoord()
    for engine_name, command in (
        ("claude", "node /opt/@anthropic-ai/claude-code/cli.js --session-id sid"),
        ("codex", "node /opt/@openai/codex/bin/codex.js --session sid"),
    ):
        world = _world(coord, command=command)
        assert "--pid 1234" in engine._registry_loss(str(tmp_path), "sid", "%7",
                                                       engine_name, False, world)
    empty = _world(coord, command="   ")
    assert not engine._registry_loss(str(tmp_path), "sid", "%7", "claude", False, empty)


def test_title_only_pm_reports_unknown_session_id(tmp_path):
    plan, coord = _plan(tmp_path), MissingCoord()
    engine.attach(tmp_path, engine.World(now=lambda: NOW), str(tmp_path), "pm-name", "%7")
    engine.check_pm(plan, tmp_path, Config(), _world(coord, command="claude -n pm-name"))
    pm = store.read(tmp_path)["pm"]
    assert pm["status"] == "live"
    assert pm["registry_loss"].startswith("session id unknown")
    assert "--session pm-name" not in pm["registry_loss"]


def test_registry_loss_waits_through_launch_grace(tmp_path):
    plan, coord = _plan(tmp_path), MissingCoord()
    engine.adopt(plan, tmp_path, engine.World(now=lambda: NOW), "a", "worker-sid", "%7",
                 str(tmp_path), "", engine="codex")
    with store.transaction(tmp_path) as doc:
        doc["workers"]["a"].update(coord_pid=1234, coord_start="proc:1")
    soon = _world(coord, at=NOW + dt.timedelta(minutes=1))
    engine.pulse(plan, tmp_path, Config(), soon, oracles_due=False)
    assert "registry_loss" not in store.read(tmp_path)["workers"]["a"]

    engine.attach(tmp_path, engine.World(now=lambda: NOW), str(tmp_path), "pm-sid", "%7")
    with store.transaction(tmp_path) as doc:
        doc["pm"].update(status="starting", session="pm-sid")
    pm_soon = _world(coord, command="claude --session-id pm-sid", at=NOW + dt.timedelta(minutes=1))
    engine.check_pm(plan, tmp_path, Config(), pm_soon)
    assert store.read(tmp_path)["pm"]["status"] == "starting"
    assert "registry_loss" not in store.read(tmp_path)["pm"]


def test_registry_proof_dissolves_existing_dead_pm_ask(tmp_path):
    plan, coord = _plan(tmp_path), MissingCoord()
    engine.attach(tmp_path, engine.World(now=lambda: NOW), str(tmp_path), "pm-sid", "%7")
    with store.transaction(tmp_path) as doc:
        doc["items"]["a"] = {"state": "running", "worker": "live"}
        doc["pm"]["session"] = "pm-sid"
    dead_pane = engine.World(coord=coord, now=lambda: NOW + dt.timedelta(minutes=10),
                             pane_pid=lambda pane: None)
    engine.check_pm(plan, tmp_path, Config(), dead_pane)
    tag = store.read(tmp_path)["pm"]["dead_ask"]
    assert tag and len(coord.asks) == 1

    engine.check_pm(plan, tmp_path, Config(),
                    _world(coord, command="claude --session-id pm-sid"))
    pm = store.read(tmp_path)["pm"]
    assert pm["status"] == "live" and not pm.get("dead_ask")
    assert coord.dissolved == [tag]


@pytest.mark.parametrize("action", ["start", "restart"])
def test_pm_start_and_restart_refuse_live_unregistered_pm(tmp_path, action):
    plan, coord = _plan(tmp_path), MissingCoord()
    (tmp_path / "pm.md").write_text("PM brief\n")
    engine.attach(tmp_path, engine.World(now=lambda: NOW), str(tmp_path), "pm-sid", "%7", "s")
    with store.transaction(tmp_path) as doc:
        doc["pm"]["session"] = "pm-sid"
    world = _world(coord, command="claude --session-id pm-sid")
    with pytest.raises(engine.EngineError, match="missing from session-coord"):
        engine.prepare_pm(plan, tmp_path, Config(), world, action)


@pytest.mark.parametrize("keep_worktree", [False, True])
def test_retire_never_deregisters_pm_or_peer(tmp_path, keep_worktree):
    plan, _, tree = setup_worker(tmp_path)
    with store.transaction(tmp_path) as doc:
        doc["workers"]["cx"].update(session="worker-sid", ours=True, token="worker-token")

    class RecordingCoord(Coord):
        def __init__(self):
            super().__init__()
            self.calls = []

        def live_sessions(self, repo):
            self.calls.append(("live_sessions", repo))
            return {"pm-sid", "worker-sid", "peer-sid"}

        def _call(self, argv):
            self.calls.append(tuple(argv))
            return 0, "", ""

    coord = RecordingCoord()

    def run(argv):
        return (0, "", "") if argv[0] == "tmux" else engine.launch_mod.default_run(argv)

    world = engine.World(coord=coord, now=lambda: NOW, run=run, scan=lambda: [],
                         pane_has_session=lambda pane, token: token == "worker-token")
    engine.worker_retire(plan, tmp_path, world, "cx", keep_worktree=keep_worktree)
    assert coord.calls == []
    assert tree.exists() is keep_worktree


def test_missing_worker_with_dead_pane_reports_gone(tmp_path):
    plan, coord = _plan(tmp_path), MissingCoord()
    engine.adopt(plan, tmp_path, engine.World(now=lambda: NOW), "a", "worker-sid", "%7",
                 str(tmp_path), "", engine="codex")
    with store.transaction(tmp_path) as doc:
        doc["workers"]["a"].update(coord_pid=1234, coord_start="proc:1")
    world = engine.World(coord=coord, now=lambda: NOW + dt.timedelta(minutes=10),
                         pane_pid=lambda pane: None, pane_exists=lambda pane: False,
                         pane_has_session=lambda pane, sid: False, scan=lambda: [])
    engine.pulse(plan, tmp_path, Config(), world, oracles_due=False)
    doc = store.read(tmp_path)
    assert doc["items"]["a"]["worker"] == "dead"
    assert "registry_loss" not in doc["workers"]["a"]
    assert any("worker gone" in a for a in render.summary(plan, doc, Config(), NOW)["attention"])


def test_unreachable_board_is_not_registry_loss(tmp_path):
    plan, coord = _plan(tmp_path), MissingCoord()
    coord.sessions = None
    engine.adopt(plan, tmp_path, engine.World(now=lambda: NOW), "a", "worker-sid", "%7",
                 str(tmp_path), "", engine="codex")
    world = _world(coord)
    engine.pulse(plan, tmp_path, Config(), world, oracles_due=False)
    doc = store.read(tmp_path)
    assert doc["items"]["a"]["worker"] == "unknown"
    assert "registry_loss" not in doc["workers"]["a"]


def test_new_worker_identity_clears_old_process_proof(tmp_path):
    world = engine.World(now=lambda: NOW)
    engine.worker_add(tmp_path, world, "w", "codex", session="sid-1", pane="%7")
    with store.transaction(tmp_path) as doc:
        doc["workers"]["w"].update(coord_pid=1234, coord_start="proc:1",
                                     registry_loss="old command")
    engine.worker_add(tmp_path, world, "w", "codex", session="sid-1", pane="%7")
    assert store.read(tmp_path)["workers"]["w"]["coord_pid"] == 1234
    engine.worker_add(tmp_path, world, "w", "codex", session="sid-2", pane="%8")
    worker = store.read(tmp_path)["workers"]["w"]
    assert "coord_pid" not in worker and "coord_start" not in worker
    assert "registry_loss" not in worker


def test_idle_worker_without_current_item_uses_its_worktree_repo(tmp_path):
    plan, coord = _plan(tmp_path), MissingCoord()
    engine.worker_add(tmp_path, engine.World(now=lambda: NOW), "idle", "codex",
                      session="worker-sid", pane="%7", worktree=str(tmp_path))
    with store.transaction(tmp_path) as doc:
        doc["workers"]["idle"].update(coord_pid=1234, coord_start="proc:1")
    world = _world(coord)
    engine.pulse(plan, tmp_path, Config(), world, oracles_due=False)
    worker = store.read(tmp_path)["workers"]["idle"]
    assert worker["worker"] == "live"
    assert "--session worker-sid" in worker["registry_loss"]

    coord.sessions = {"worker-sid"}
    engine.pulse(plan, tmp_path, Config(), world, oracles_due=False)
    assert "registry_loss" not in store.read(tmp_path)["workers"]["idle"]


def test_registry_loss_keeps_parked_worker_parked(tmp_path):
    plan, coord = _plan(tmp_path), MissingCoord()
    engine.adopt(plan, tmp_path, engine.World(now=lambda: NOW), "a", "worker-sid", "%7",
                 str(tmp_path), "", engine="codex")
    with store.transaction(tmp_path) as doc:
        doc["items"]["a"].update(state="parked", worker="parked")
        doc["workers"]["a"].update(worker="parked", coord_pid=1234, coord_start="proc:1")
    world = _world(coord)

    engine.pulse(plan, tmp_path, Config(), world, oracles_due=False)
    doc = store.read(tmp_path)
    assert doc["workers"]["a"]["worker"] == "parked"
    assert doc["items"]["a"]["state"] == "parked"
    assert "--session worker-sid" in doc["workers"]["a"]["registry_loss"]
    assert engine._idle_worker_status(plan, doc["workers"]["a"], world, world.now()) == "parked"
    with pytest.raises(engine.EngineError, match="parked"):
        engine.assign(plan, tmp_path, world, "a", "a")


def test_coord_dissolve_requires_confirmation():
    ok = Coord(run=lambda argv: (0, "dissolved A-TEST\n", ""))
    assert ok.ask_dissolve("/repo", "A-TEST")[0] is True
    wrong = Coord(run=lambda argv: (0, "not a git repo\n", ""))
    assert wrong.ask_dissolve("/repo", "A-TEST")[0] is False
