"""A live pane whose presence record was swept needs registration, not a restart."""

from __future__ import annotations

import datetime as dt
import json

from zamu import engine, render, store
from zamu.config import Config
from zamu.coord import Coord
from zamu.plan import parse
from zamu.procs import Proc

NOW = dt.datetime(2026, 12, 6, tzinfo=dt.timezone.utc)


class MissingCoord(Coord):
    def __init__(self):
        self.sessions: set[str] = set()
        self.asks: list[str] = []

    def live_sessions(self, repo):
        return self.sessions

    def live_target(self, repo, target):
        return target in self.sessions

    def ask_add(self, repo, tag, kind, text, depends_on=()):
        self.asks.append(text)
        return True, "filed"


def _plan(tmp_path):
    return parse('[plan]\nname="p"\n[items.a]\ntitle="A"\nkind="build"\n'
                 f'repo="{tmp_path}"\noracle="manual"\n', tmp_path / "plan.toml")


def _world(coord, pane="%7", command="codex --no-daemon", pid=1234):
    return engine.World(
        coord=coord, now=lambda: NOW, pane_pid=lambda p: 100 if p == pane else None,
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
                if "missing from session-coord" in a)
    assert "worker a" in line
    assert f"--repo {tmp_path}" in line
    assert "--session worker-sid --pane %7 --engine codex --pid 1234" in line
    assert not any("worker gone" in a for a in render.summary(plan, doc, Config(), NOW)["attention"])

    coord.sessions.add("worker-sid")
    engine.pulse(plan, tmp_path, Config(), world, oracles_due=False)
    assert not any("missing from session-coord" in a for a in
                   render.summary(plan, store.read(tmp_path), Config(), NOW)["attention"])


def test_live_pm_missing_from_registry_does_not_file_dead_pm_ask(tmp_path):
    plan, coord = _plan(tmp_path), MissingCoord()
    engine.attach(tmp_path, engine.World(now=lambda: NOW), str(tmp_path), "pm-sid", "%7")
    with store.transaction(tmp_path) as doc:
        doc["items"]["a"] = {"state": "running", "worker": "live"}
    world = _world(coord, command="claude --session-id pm-sid", pid=5678)

    changes = engine.check_pm(plan, tmp_path, Config(), world)
    doc = store.read(tmp_path)
    assert doc["pm"]["status"] == "live"
    assert not doc["pm"].get("dead_ask")
    assert coord.asks == []
    assert any("--session pm-sid --pane %7 --engine claude --pid 5678" in a for a in changes)
    assert any("PM pm-sid missing from session-coord" in a for a in
               render.summary(plan, doc, Config(), NOW)["attention"])

    coord.sessions.add("pm-sid")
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
    coord = Coord(run=lambda argv: (0, json.dumps(rows), ""))
    engine.attach(tmp_path, engine.World(now=lambda: NOW), str(tmp_path), "pm-name", "%7")
    world = _world(coord, command="claude -n pm-name", pid=5678)

    engine.check_pm(plan, tmp_path, Config(), world)
    assert store.read(tmp_path)["pm"]["session"] == "real-session-id"
    rows.clear()
    engine.check_pm(plan, tmp_path, Config(), world)
    assert "--session real-session-id --pane %7" in store.read(tmp_path)["pm"]["registry_loss"]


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
