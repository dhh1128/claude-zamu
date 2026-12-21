"""A trust dialog is page-worthy on the first watcher pass."""

import datetime as dt
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from zamu import cli, engine, launch as launch_mod, store, watch
from zamu.config import Config
from zamu.coord import Coord
from zamu.plan import load

from fakes import make_repo


T0 = dt.datetime(2026, 12, 6, 12, tzinfo=dt.timezone.utc)


class Messages(Coord):
    def __init__(self):
        self.sent = []

    def live_sessions(self, repo):
        return None

    def live_target(self, repo, target):
        return None

    def msg(self, repo, target, text):
        self.sent.append((target, text))
        return True, ""


@pytest.mark.parametrize("fixture", ["claude_trust_pane.txt",
                                     "claude_trust_pane_2_1_354.txt"])
def test_watcher_pages_pm_after_launch_and_relaunch(tmp_path, fixture):
    plan_dir = tmp_path / "plan"
    plan_dir.mkdir()
    repo = make_repo(tmp_path, "repo")
    (plan_dir / "plan.toml").write_text(
        '[plan]\nautolaunch = false\n[items.a]\ntitle = "A"\nkind = "build"\n'
        f'repo = "{repo}"\noracle = "manual"\n')
    plan = load(plan_dir / "plan.toml", name="plan")
    engine.attach(plan_dir, engine.World(now=lambda: T0), str(repo), "pm", "%1")
    full = (Path(__file__).parent / "fixtures" / fixture).read_text()
    capture = "\n".join(full.splitlines()[-15:])
    messages = Messages()
    panes = iter(("%5", "%6"))

    def run(argv):
        if list(argv[:2]) == ["tmux", "new-window"]:
            return 0, next(panes), ""
        return launch_mod.default_run(argv)

    def pane_capture(pane):
        calls = []

        def fake_run(argv, **kwargs):
            calls.append(argv)
            return SimpleNamespace(returncode=0, stdout=capture)

        with patch.object(cli.subprocess, "run", side_effect=fake_run):
            result = cli._pane_capture(pane)
        assert calls == [["tmux", "capture-pane", "-p", "-e", "-t", pane]]
        return result

    def world():
        return engine.World(coord=messages, run=run, now=lambda: T0,
                            pane_has_session=lambda pane, session: True,
                            pane_activity=lambda pane: T0.timestamp(),
                            pane_capture=pane_capture)

    cfg = Config()
    (launch,) = engine.prepare(plan, plan_dir, cfg, world(), ["a"])
    assert engine.commit_launch(plan, plan_dir, cfg, world(), launch)["pane"] == "%5"
    first = watch.tick(plan_dir, Config(), world, oracles_due=False)
    assert first.attention == [
        "a: trust dialog in pane %5; Claude Code is waiting for folder trust"]
    assert len(messages.sent) == 1
    assert "trust dialog in pane %5" in messages.sent[0][1]

    second = watch.tick(plan_dir, Config(), world, oracles_due=False)
    assert second.attention == []
    assert len(messages.sent) == 1
    assert store.read(plan_dir)["items"]["a"]["trust_dialog"] is True

    with store.transaction(plan_dir) as doc:
        doc["items"]["a"]["worker"] = "dead"
        doc["workers"]["a"]["worker"] = "dead"
    (relaunch,) = engine.prepare(plan, plan_dir, cfg, world(), ["a"], relaunch=True)
    assert engine.commit_launch(plan, plan_dir, cfg, world(), relaunch)["pane"] == "%6"
    assert "trust_dialog" not in store.read(plan_dir)["items"]["a"]
    again = watch.tick(plan_dir, cfg, world, oracles_due=False)
    assert again.attention == [
        "a: trust dialog in pane %6; Claude Code is waiting for folder trust"]
    assert len(messages.sent) == 2
