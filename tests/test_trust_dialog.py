"""A trust dialog is page-worthy on the first watcher pass."""

import datetime as dt
from pathlib import Path

from zamu import engine, store, watch
from zamu.config import Config
from zamu.coord import Coord
from zamu.plan import load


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


def test_watcher_pages_pm_on_first_trust_dialog_pulse(tmp_path):
    plan_dir = tmp_path / "plan"
    plan_dir.mkdir()
    repo = tmp_path / "repo"
    repo.mkdir()
    (plan_dir / "plan.toml").write_text(
        '[plan]\nautolaunch = false\n[items.a]\ntitle = "A"\nkind = "build"\n'
        f'repo = "{repo}"\noracle = "manual"\n')
    plan = load(plan_dir / "plan.toml", name="plan")
    engine.adopt(plan, plan_dir, engine.World(now=lambda: T0), "a", "session-a", "%5",
                 str(repo), "")
    engine.attach(plan_dir, engine.World(now=lambda: T0), str(repo), "pm", "%1")
    capture = (Path(__file__).parent / "fixtures" / "claude_trust_pane.txt").read_text()
    messages = Messages()

    def world():
        return engine.World(coord=messages, now=lambda: T0,
                            pane_has_session=lambda pane, session: True,
                            pane_activity=lambda pane: T0.timestamp(),
                            pane_capture=lambda pane: capture)

    first = watch.tick(plan_dir, Config(), world, oracles_due=False)
    assert first.attention == [
        "a: trust dialog in pane %5; Claude Code is waiting for folder trust"]
    assert len(messages.sent) == 1
    assert "trust dialog in pane %5" in messages.sent[0][1]

    second = watch.tick(plan_dir, Config(), world, oracles_due=False)
    assert second.attention == []
    assert len(messages.sent) == 1
    assert store.read(plan_dir)["items"]["a"]["trust_dialog"] is True


def test_a_new_pane_has_a_distinct_trust_notice_key():
    first = "a: trust dialog in pane %5; Claude Code is waiting for folder trust"
    second = "a: trust dialog in pane %6; Claude Code is waiting for folder trust"
    assert watch.key(first) != watch.key(second)
