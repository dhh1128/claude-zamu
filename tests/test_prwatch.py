"""PR watching: a review, CI turn or merge on a watched PR reaches the PM without anyone looking.

Incident, 2026-11-28: a conditional approval on keri-oxidized#360 sat for three days because
zamu watched the worker's pane and the oracle, never the PR. Every GitHub call here goes
through the oracle runner seam, so no test touches the network or posts anything.
"""

from __future__ import annotations

import datetime as dt
import json

import pytest

from zamu import config, engine, prwatch, render, store
from zamu.coord import Coord
from zamu.plan import PlanError, parse

T0 = dt.datetime(2026, 11, 28, 12, 0, tzinfo=dt.timezone.utc)
URL = "https://github.com/org/lib/pull/360"


def node(**kw):
    n = {"state": "OPEN", "isDraft": False, "mergeable": "MERGEABLE",
         "updatedAt": "2026-11-28T10:00:00Z",
         "commits": {"nodes": [{"commit": {"oid": "a" * 40, "author": {"user": {"login": "me"}},
                                           "statusCheckRollup": {"state": "SUCCESS"}}}]},
         "reviews": {"nodes": []}, "comments": {"nodes": []}}
    n.update(kw)
    return n


def review(rid, who, state, at, inline=0, typename="User"):
    return {"id": rid, "state": state, "submittedAt": at,
            "author": {"login": who, "__typename": typename}, "comments": {"totalCount": inline}}


def comment(cid, who, at, typename="User"):
    return {"id": cid, "createdAt": at, "author": {"login": who, "__typename": typename}}


def snap(**kw):
    return prwatch.snapshot(node(**kw))


# --- the diff -------------------------------------------------------------------------------

def test_first_sight_reports_only_reviews_newer_than_the_last_report():
    since = dt.datetime(2026, 11, 27, tzinfo=dt.timezone.utc)
    new = snap(reviews={"nodes": [review("r1", "ak", "COMMENTED", "2026-11-26T00:00:00Z"),
                                  review("r2", "ak", "APPROVED", "2026-11-28T09:00:00Z", 3)]})
    out, rec = prwatch.changes(None, new, "me", since, T0, 7)
    assert out == [("ak approved with 3 inline comments", True)]
    assert rec["seen"] == ["r1", "r2"]
    again, _ = prwatch.changes(rec, new, "me", since, T0, 7)
    assert again == []


def test_own_account_and_bots_are_not_news():
    new = snap(reviews={"nodes": [review("r1", "copilot-pull-request-reviewer", "COMMENTED",
                                         "2026-11-28T09:00:00Z", typename="Bot")]},
               comments={"nodes": [comment("c1", "me", "2026-11-28T09:00:00Z"),
                                   comment("c2", "ci-app[bot]", "2026-11-28T09:00:00Z"),
                                   comment("c3", "bob", "2026-11-28T09:30:00Z")]})
    out, _ = prwatch.changes({"state": "OPEN", "seen": []}, new, "me", None, T0, 7)
    assert out == [("bob commented", True)]


def test_ci_conflict_merge_draft_and_foreign_push():
    base = prwatch.changes(None, snap(), "me", None, T0, 7)[1]
    red = snap(commits={"nodes": [{"commit": {"oid": "b" * 40, "author": {"user": {"login": "me"}},
                                              "statusCheckRollup": {"state": "FAILURE"}}}]})
    out, rec = prwatch.changes(base, red, "me", None, T0, 7)
    assert out == [("CI failing on bbbbbbbb", True)]
    pending = snap(commits={"nodes": [{"commit": {"oid": "b" * 40, "author": {"user": {"login": "me"}},
                                                  "statusCheckRollup": {"state": "PENDING"}}}]})
    out, rec = prwatch.changes(rec, pending, "me", None, T0, 7)
    assert out == [] and rec["ci"] == "FAILURE"
    out, rec = prwatch.changes(rec, snap(commits={"nodes": [{"commit": {
        "oid": "c" * 40, "author": {"user": {"login": "sam"}},
        "statusCheckRollup": {"state": "SUCCESS"}}}]}), "me", None, T0, 7)
    assert ("head moved to cccccccc by sam", True) in out
    out, rec = prwatch.changes(rec, snap(mergeable="CONFLICTING", isDraft=True), "me", None, T0, 7)
    assert ("conflicts with its base", True) in out and ("turned back to draft", False) in out
    out, _ = prwatch.changes(rec, snap(state="MERGED"), "me", None, T0, 7)
    assert ("merged", False) in out


def test_stale_is_said_once_per_quiet_spell():
    quiet = snap(updatedAt="2026-11-18T00:00:00Z")
    out, rec = prwatch.changes({"state": "OPEN", "updated": quiet["updated"]}, quiet, "me",
                               None, T0, 7)
    assert out == [("no activity for 10d", False)]
    assert prwatch.changes(rec, quiet, "me", None, T0, 7)[0] == []


# --- the query ------------------------------------------------------------------------------

def test_fetch_reads_each_pr_and_names_what_it_could_not_read():
    calls = []

    def run(argv, cwd, timeout):
        calls.append(argv)
        return 1, json.dumps({"data": {"viewer": {"login": "me"},
                                       "repository": {"p360": node(), "p9": None}},
                              "errors": [{"message": "Could not resolve to a PullRequest"}]})
    viewer, got = prwatch.fetch("org/lib", [360, 9], run)
    assert viewer == "me" and got[360]["state"] == "OPEN"
    assert "Could not resolve" in got[9]
    assert len(calls) == 1 and calls[0][:3] == ["gh", "api", "graphql"]
    assert "owner=org" in calls[0] and "name=lib" in calls[0]

    _, got = prwatch.fetch("org/gone", [1], lambda a, c, t: (1, '{"data":{"repository":null}}'))
    assert got[1].startswith("repository unreadable")
    _, got = prwatch.fetch("org/x", [1], lambda a, c, t: (4, "auth required"))
    assert "exited 4" in got[1]


# --- the plan -------------------------------------------------------------------------------

def test_plan_and_items_may_declare_extra_prs(tmp_path):
    p = tmp_path / "plan.toml"
    plan = parse('[plan]\nwatch_prs = ["org/up#5"]\n[items.a]\ntitle="A"\nkind="build"\n'
                 'repo="/r"\noracle="manual"\nwatch_prs = ["https://github.com/o/r/pull/7"]\n', p)
    assert plan.watch_prs == ("org/up#5",) and plan.items["a"].watch_prs == ("https://github.com/o/r/pull/7",)
    with pytest.raises(PlanError):
        parse('[plan]\nwatch_prs = ["not a pr"]\n[items.a]\ntitle="A"\nkind="build"\n'
              'repo="/r"\noracle="manual"\n', p)


# --- the engine -----------------------------------------------------------------------------

class FakeCoord(Coord):
    def __init__(self, live=True):
        self.msgs = []
        self.live = live

    def live_sessions(self, repo):
        return {"sid-1"} if self.live else set()

    def board(self, repo):
        return [{"session_id": "sid-1", "pane": "%5", "engine": "claude"}] if self.live else []

    def ask_add(self, repo, tag, kind, text, depends_on=()):
        return True, f"filed {tag}"

    def open_asks(self, repo):
        return set()

    def msg(self, repo, target, text, worker=False, no_ring=False):
        self.msgs.append((target, text, worker))
        return True, "filed for worker" if worker else ""

    def unread_ids(self, repo, session):
        return None


class GH:
    """Answers the GraphQL query with whatever node the test sets; counts calls."""

    def __init__(self, n):
        self.node = n
        self.calls = 0
        self.fail = False

    def __call__(self, argv, cwd, timeout):
        if argv[:3] == ["gh", "api", "graphql"]:
            self.calls += 1
            if self.fail:
                return 1, "error connecting to api.github.com"
            return 0, json.dumps({"data": {"viewer": {"login": "me"},
                                           "repository": {"p360": self.node}}})
        return 0, "OPEN"


@pytest.fixture
def plan_dir(tmp_path):
    # These tests step in hours; the daily default has its own test below.
    (tmp_path / "config.toml").write_text("pr_watch_minutes = 30\n")
    d = config.plans_dir() / "p"
    d.mkdir(parents=True)
    (d / "plan.toml").write_text('[items.a]\ntitle="A"\nkind="build"\nrepo="/r"\noracle="manual"\n')
    return d


def load(d):
    from zamu.plan import load as ld
    return ld(d / "plan.toml", name="p")


def world(gh, coord, now):
    return engine.World(coord=coord, oracle_run=gh, now=lambda: now,
                        pane_exists=lambda p: True, pane_has_session=lambda p, s: True)


def reviewing(d, coord, gh):
    plan = load(d)
    with store.transaction(d) as doc:
        doc["items"]["a"] = {"state": "running", "session": "sid-1", "pane": "%5",
                             "engine": "claude", "worker": "live",
                             "launched": "2026-11-26T00:00:00Z"}
    engine.report(plan, d, world(gh, coord, dt.datetime(2026, 11, 27, tzinfo=dt.timezone.utc)),
                  "a", "review", f"PR open: {URL}")
    return plan


def test_a_review_after_the_worker_went_idle_reaches_the_board_and_the_worker(plan_dir):
    coord = FakeCoord()
    gh = GH(node(reviews={"nodes": [review("r2", "akorzan", "APPROVED", "2026-11-28T09:00:00Z", 2)]}))
    plan = reviewing(plan_dir, coord, gh)
    assert store.read(plan_dir)["items"]["a"]["prs"] == ["org/lib#360"]

    got = engine.pulse(plan, plan_dir, config.load(), world(gh, coord, T0))
    assert "a: PR org/lib#360 akorzan approved with 2 inline comments" in got["changes"]
    told = [m for m in coord.msgs if m[2]]
    assert len(told) == 1 and "org/lib#360" in told[0][1] and "akorzan approved" in told[0][1]
    attention = render.summary(plan, store.read(plan_dir), config.load(), T0)["attention"]
    assert any("PR org/lib#360 akorzan approved" in a and "worker told" in a for a in attention)

    # Within the cadence: no second query at all.
    engine.pulse(plan, plan_dir, config.load(), world(gh, coord, T0 + dt.timedelta(minutes=5)))
    assert gh.calls == 1
    # After it: queried again, nothing new, nothing said.
    later = T0 + dt.timedelta(hours=1)
    got = engine.pulse(plan, plan_dir, config.load(), world(gh, coord, later))
    assert gh.calls == 2 and not [c for c in got["changes"] if "PR" in c]
    assert len([m for m in coord.msgs if m[2]]) == 1

    # The worker reports: the news has been taken up and leaves the board.
    engine.report(plan, plan_dir, world(gh, coord, later), "a", "running", "addressing review")
    attention = render.summary(plan, store.read(plan_dir), config.load(), later)["attention"]
    assert not any("org/lib#360" in a for a in attention)


def test_a_dead_worker_is_not_told_and_the_board_says_to_tell_it(plan_dir):
    coord = FakeCoord(live=False)
    gh = GH(node(reviews={"nodes": [review("r2", "akorzan", "CHANGES_REQUESTED", "2026-11-28T09:00:00Z")]}))
    plan = reviewing(plan_dir, coord, gh)
    engine.pulse(plan, plan_dir, config.load(), world(gh, coord, T0))
    assert not [m for m in coord.msgs if m[2]]
    attention = render.summary(plan, store.read(plan_dir), config.load(), T0)["attention"]
    assert any("akorzan requested changes" in a and "tell its worker" in a for a in attention)


def test_an_unreadable_pr_is_reported_once(plan_dir):
    coord = FakeCoord()
    gh = GH(node())
    plan = reviewing(plan_dir, coord, gh)
    gh.fail = True
    said = []
    for h in range(4):
        got = engine.pulse(plan, plan_dir, config.load(),
                           world(gh, coord, T0 + dt.timedelta(hours=h)))
        said += [c for c in got["changes"] if "unreadable" in c]
    assert len(said) == 1 and gh.calls == 4
    attention = render.summary(plan, store.read(plan_dir), config.load(), T0)["attention"]
    assert any("org/lib#360 unreadable" in a for a in attention)
    gh.fail = False
    engine.pulse(plan, plan_dir, config.load(), world(gh, coord, T0 + dt.timedelta(hours=5)))
    attention = render.summary(plan, store.read(plan_dir), config.load(), T0)["attention"]
    assert not any("unreadable" in a for a in attention)


def test_plan_level_prs_are_watched_until_they_close_and_ack_clears_them(plan_dir):
    (plan_dir / "plan.toml").write_text(
        '[plan]\nwatch_prs = ["org/lib#360"]\n'
        '[items.a]\ntitle="A"\nkind="build"\nrepo="/r"\noracle="manual"\n')
    plan = load(plan_dir)
    coord = FakeCoord()
    gh = GH(node())
    engine.pulse(plan, plan_dir, config.load(), world(gh, coord, T0))
    gh.node = node(comments={"nodes": [comment("c1", "sam", "2026-11-28T13:00:00Z")]})
    later = T0 + dt.timedelta(hours=1)
    got = engine.pulse(plan, plan_dir, config.load(), world(gh, coord, later))
    assert "plan: PR org/lib#360 sam commented" in got["changes"]
    attention = render.summary(plan, store.read(plan_dir), config.load(), later)["attention"]
    assert any(a.startswith("PR org/lib#360 sam commented") for a in attention)
    engine.pr_ack(plan, plan_dir, world(gh, coord, later), "org/lib#360")
    attention = render.summary(plan, store.read(plan_dir), config.load(), later)["attention"]
    assert not any("org/lib#360" in a for a in attention)

    gh.node = node(state="MERGED")
    got = engine.pulse(plan, plan_dir, config.load(), world(gh, coord, later + dt.timedelta(hours=1)))
    assert "plan: PR org/lib#360 merged" in got["changes"]
    engine.pulse(plan, plan_dir, config.load(), world(gh, coord, later + dt.timedelta(hours=2)))
    assert gh.calls == 3


@pytest.mark.parametrize("terminal,phrase", [("MERGED", "merged"),
                                              ("CLOSED", "closed without merging")])
def test_plan_watch_remembers_terminal_pr_after_item_finishes(plan_dir, terminal, phrase):
    (plan_dir / "plan.toml").write_text(
        '[plan]\nwatch_prs = ["org/lib#360"]\n'
        '[items.a]\ntitle="A"\nkind="build"\nrepo="/r"\noracle="manual"\n'
        'watch_prs = ["org/lib#360"]\n')
    plan = load(plan_dir)
    coord, gh = FakeCoord(), GH(node())
    engine.pulse(plan, plan_dir, config.load(), world(gh, coord, T0))
    gh.node = node(state=terminal)
    at = T0 + dt.timedelta(hours=1)
    first = engine.pulse(plan, plan_dir, config.load(), world(gh, coord, at))
    assert f"a: PR org/lib#360 {phrase}" in first["changes"]
    engine.mark(plan, plan_dir, world(gh, coord, at), "a", "done", "item complete")

    after = engine.pulse(plan, plan_dir, config.load(), world(gh, coord,
                         at + dt.timedelta(hours=1)))
    again = engine.pulse(plan, plan_dir, config.load(), world(gh, coord,
                         at + dt.timedelta(hours=2)))

    assert not [line for pass_ in (after, again) for line in pass_["changes"] if "PR org/lib#360" in line]
    assert gh.calls == 2
    assert store.read(plan_dir)["prs"]["org/lib#360"]["state"] == terminal


@pytest.mark.parametrize("ack_first", [False, True])
def test_item_news_does_not_resurface_when_plan_watch_takes_over(plan_dir, ack_first):
    (plan_dir / "plan.toml").write_text(
        '[plan]\nwatch_prs = ["org/lib#360"]\n'
        '[items.a]\ntitle="A"\nkind="build"\nrepo="/r"\noracle="manual"\n'
        'watch_prs = ["org/lib#360"]\n')
    plan = load(plan_dir)
    coord = FakeCoord()
    gh = GH(node(comments={"nodes": [comment("c1", "sam", "2026-11-28T11:00:00Z")]}))
    first = engine.pulse(plan, plan_dir, config.load(), world(gh, coord, T0))
    assert "a: PR org/lib#360 sam commented" in first["changes"]
    if ack_first:
        engine.pr_ack(plan, plan_dir, world(gh, coord, T0), "a")
    engine.mark(plan, plan_dir, world(gh, coord, T0), "a", "done", "item complete")

    later = T0 + dt.timedelta(hours=1)
    after = engine.pulse(plan, plan_dir, config.load(), world(gh, coord, later))

    assert not [line for line in after["changes"] if "PR org/lib#360" in line]
    assert not [line for line in render.summary(plan, store.read(plan_dir), config.load(), later)["attention"]
                if "org/lib#360" in line]
    assert store.read(plan_dir)["prs"]["org/lib#360"]["items"] == []


def test_cadence_is_configurable_and_oracle_free_pulses_never_query(plan_dir, tmp_path):
    (tmp_path / "config.toml").write_text("pr_watch_minutes = 120\n")
    coord = FakeCoord()
    gh = GH(node())
    plan = reviewing(plan_dir, coord, gh)
    cfg = config.load()
    engine.pulse(plan, plan_dir, cfg, world(gh, coord, T0), oracles_due=False)
    assert gh.calls == 0
    engine.pulse(plan, plan_dir, cfg, world(gh, coord, T0))
    engine.pulse(plan, plan_dir, cfg, world(gh, coord, T0 + dt.timedelta(minutes=90)))
    assert gh.calls == 1
    engine.pulse(plan, plan_dir, cfg, world(gh, coord, T0 + dt.timedelta(minutes=121)))
    assert gh.calls == 2


def test_prs_command_lists_checks_and_acks(plan_dir, monkeypatch, capsys):
    from zamu import cli
    coord = FakeCoord(live=False)
    gh = GH(node(comments={"nodes": [comment("c1", "sam", "2026-11-28T09:00:00Z")]}))
    reviewing(plan_dir, coord, gh)
    monkeypatch.setattr(cli, "world", lambda: world(gh, coord, T0))
    assert cli.main(["prs", "--plan", "p"]) == 0
    assert "org/lib#360  (a)  not read yet" in capsys.readouterr().out
    assert cli.main(["prs", "--plan", "p", "--check"]) == 0
    out = capsys.readouterr().out
    assert "a: PR org/lib#360 sam commented" in out and "open: sam commented" in out
    assert cli.main(["prs", "--plan", "p", "--ack", "a"]) == 0
    assert cli.main(["prs", "--plan", "p"]) == 0
    assert "open:" not in capsys.readouterr().out


# --- findings from the first hostile review -------------------------------------------------

class FlakyCoord(FakeCoord):
    """Live on the board, but the inbox refuses the first `fail` tells."""

    def __init__(self, fail):
        super().__init__(live=True)
        self.fail = fail

    def msg(self, repo, target, text, worker=False, no_ring=False):
        if worker and self.fail:
            self.fail -= 1
            self.msgs.append((target, text, "refused"))
            return False, "inbox unavailable"
        return super().msg(repo, target, text, worker, no_ring)


def test_a_failed_tell_is_retried_and_only_what_was_sent_counts_as_told(plan_dir):
    coord = FlakyCoord(fail=1)
    gh = GH(node(reviews={"nodes": [review("r2", "akorzan", "CHANGES_REQUESTED", "2026-11-28T09:00:00Z")]}))
    plan = reviewing(plan_dir, coord, gh)
    engine.pulse(plan, plan_dir, config.load(), world(gh, coord, T0))
    attention = render.summary(plan, store.read(plan_dir), config.load(), T0)["attention"]
    assert any("requested changes" in a and "tell its worker" in a for a in attention)

    later = T0 + dt.timedelta(hours=1)
    engine.pulse(plan, plan_dir, config.load(), world(gh, coord, later))
    delivered = [m for m in coord.msgs if m[2] is True]
    assert len(delivered) == 1 and "akorzan requested changes" in delivered[0][1]
    attention = render.summary(plan, store.read(plan_dir), config.load(), later)["attention"]
    assert any("requested changes" in a and "worker told" in a for a in attention)
    # Told once is enough: the next pass does not repeat it.
    engine.pulse(plan, plan_dir, config.load(), world(gh, coord, later + dt.timedelta(hours=1)))
    assert len([m for m in coord.msgs if m[2] is True]) == 1


def test_first_sight_without_a_report_looks_back_a_day(plan_dir):
    (plan_dir / "plan.toml").write_text(
        '[items.a]\ntitle="A"\nkind="external"\noracle="pr:Org/Lib#360"\n')
    plan = load(plan_dir)
    gh = GH(node(comments={"nodes": [comment("c0", "sam", "2026-11-20T00:00:00Z"),
                                     comment("c1", "sam", "2026-11-28T10:02:00Z")]}))
    got = engine.pulse(plan, plan_dir, config.load(), world(gh, FakeCoord(), T0))
    assert [c for c in got["changes"] if "PR" in c] == ["a: PR org/lib#360 sam commented"]


def test_a_malformed_answer_is_unreadable_and_does_not_stop_the_pulse(plan_dir):
    coord = FakeCoord()
    gh = GH(node(reviews={"nodes": [{"id": "r1", "state": "APPROVED", "submittedAt": 7,
                                     "author": {"login": "x"}, "comments": None}]},
                 commits="nonsense"))
    plan = reviewing(plan_dir, coord, gh)
    for h in range(2):
        got = engine.pulse(plan, plan_dir, config.load(), world(gh, coord, T0 + dt.timedelta(hours=h)))
    assert any("unreadable: unexpected answer" in c for c in got["changes"])
    assert store.read(plan_dir)["pr_watch"]["last_pass"]


def test_no_viewer_is_a_failed_read():
    run = lambda a, c, t: (0, json.dumps({"data": {"repository": {"p1": node()}}}))
    viewer, got = prwatch.fetch("o/r", [1], run)
    assert viewer == "" and "which account" in got[1]


def test_refs_are_case_insensitive():
    assert prwatch.refs_in("see https://github.com/Org/Lib/pull/3") == ["org/lib#3"]
    assert prwatch.ref("Org/Lib#3") == "org/lib#3"


def test_each_owner_must_be_told_or_report(plan_dir):
    (plan_dir / "plan.toml").write_text(
        '[items.a]\ntitle="A"\nkind="build"\nrepo="/r"\noracle="pr:org/lib#360"\n'
        '[items.b]\ntitle="B"\nkind="build"\nrepo="/r"\noracle="manual"\nwatch_prs=["org/lib#360"]\n')
    plan = load(plan_dir)
    coord = FakeCoord()
    with store.transaction(plan_dir) as doc:
        doc["items"]["a"] = {"state": "running", "session": "sid-1", "pane": "%5",
                             "engine": "claude", "worker": "live"}
        doc["items"]["b"] = {"state": "running", "session": "sid-9", "pane": "%9",
                             "engine": "claude", "worker": "dead"}
    gh = GH(node(comments={"nodes": [comment("c1", "sam", "2026-11-28T11:00:00Z")]}))
    engine.pulse(plan, plan_dir, config.load(), world(gh, coord, T0))
    attention = render.summary(plan, store.read(plan_dir), config.load(), T0)["attention"]
    assert any(a.startswith("a,b: PR org/lib#360 sam commented") and a.endswith("tell b")
               for a in attention)


# --- findings from the second hostile review ------------------------------------------------

def test_first_sight_uses_the_oldest_owner_report(plan_dir):
    (plan_dir / "plan.toml").write_text(
        '[items.a]\ntitle="A"\nkind="external"\noracle="pr:org/lib#360"\n'
        '[items.b]\ntitle="B"\nkind="external"\noracle="manual"\nwatch_prs=["org/lib#360"]\n')
    plan = load(plan_dir)
    with store.transaction(plan_dir) as doc:
        doc["items"]["a"] = {"last_report": "2026-11-01T00:00:00Z"}
        doc["items"]["b"] = {"last_report": "2026-11-28T00:00:00Z"}
    gh = GH(node(comments={"nodes": [comment("c1", "sam", "2026-11-15T00:00:00Z")]}))
    got = engine.pulse(plan, plan_dir, config.load(), world(gh, FakeCoord(), T0))
    assert "a,b: PR org/lib#360 sam commented" in got["changes"]


def test_watch_keys_keep_pr_numbers_and_drop_the_delivery_tail():
    from zamu import watch
    a = watch.key("a: PR org/lib#360 sam commented; tell its worker")
    assert a == watch.key("a: PR org/lib#360 sam commented; worker told")
    assert a != watch.key("a: PR org/lib#361 sam commented; tell its worker")


def test_finished_items_prs_are_forgotten_and_owed_news_outlives_the_cap(plan_dir):
    coord = FakeCoord(live=False)
    gh = GH(node(comments={"nodes": [comment(f"c{k}", "sam", f"2026-11-28T11:{k:02d}:00Z")
                                     for k in range(12)]}))
    plan = reviewing(plan_dir, coord, gh)
    engine.pulse(plan, plan_dir, config.load(), world(gh, coord, T0))
    assert len(store.read(plan_dir)["prs"]["org/lib#360"]["news"]) == 12
    engine.mark(plan, plan_dir, world(gh, coord, T0), "a", "done", "landed")
    engine.pulse(plan, plan_dir, config.load(), world(gh, coord, T0 + dt.timedelta(hours=1)))
    assert "org/lib#360" not in store.read(plan_dir)["prs"]


def test_daily_by_default_with_one_quick_retry_after_a_failure(plan_dir, tmp_path):
    (tmp_path / "config.toml").write_text("")
    coord = FakeCoord()
    gh = GH(node())
    plan = reviewing(plan_dir, coord, gh)
    cfg = config.load()
    assert cfg.pr_watch_minutes == 1440
    at = lambda h, m=0: world(gh, coord, T0 + dt.timedelta(hours=h, minutes=m))
    engine.pulse(plan, plan_dir, cfg, at(0))
    engine.pulse(plan, plan_dir, cfg, at(12))
    assert gh.calls == 1
    gh.fail = True
    engine.pulse(plan, plan_dir, cfg, at(24))
    engine.pulse(plan, plan_dir, cfg, at(24, 10))
    assert gh.calls == 2
    gh.fail = False
    got = engine.pulse(plan, plan_dir, cfg, at(24, 31))
    assert gh.calls == 3 and not [c for c in got["changes"] if "unreadable" in c]
    engine.pulse(plan, plan_dir, cfg, at(25))
    assert gh.calls == 3 and "retry_at" not in store.read(plan_dir)["pr_watch"]


def test_prs_reported_before_the_upgrade_are_watched(plan_dir):
    plan = load(plan_dir)
    doc = {"items": {"a": {"state": "review", "last_line": f"PR {URL} head ea165d7",
                           "evidence": [{"ref": "https://github.com/org/app/pull/5", "by": "w"}]}}}
    assert sorted(prwatch.watched(plan, doc, {"a": "review"})) == ["org/app#5", "org/lib#360"]


def test_a_newly_watched_pr_is_read_without_waiting_for_the_cadence(plan_dir, tmp_path):
    (tmp_path / "config.toml").write_text("")
    coord = FakeCoord()
    gh = GH(node())
    plan = load(plan_dir)
    engine.pulse(plan, plan_dir, config.load(), world(gh, coord, T0))
    assert gh.calls == 0  # nothing watched yet, but the pass is logged
    with store.transaction(plan_dir) as doc:
        doc["items"]["a"] = {"state": "review", "last_line": f"PR {URL}"}
    engine.pulse(plan, plan_dir, config.load(), world(gh, coord, T0 + dt.timedelta(minutes=5)))
    assert gh.calls == 1
    engine.pulse(plan, plan_dir, config.load(), world(gh, coord, T0 + dt.timedelta(minutes=10)))
    assert gh.calls == 1


# --- restarting a worker for its PR, under autolaunch (Daniel, Q-H8HG) ----------------------

def revivable(tmp_path, *, autolaunch=True, worker="dead", state="review", parked=False):
    repo = tmp_path / "repo"
    tree = repo / ".worktrees" / "a"
    tree.mkdir(parents=True)
    d = config.plans_dir() / f"rv{len(list(config.plans_dir().glob('rv*'))) if config.plans_dir().exists() else 0}"
    d.mkdir(parents=True)
    (d / "plan.toml").write_text(
        f'[plan]\nautolaunch = {"true" if autolaunch else "false"}\n'
        f'[items.a]\ntitle="A"\nkind="build"\nrepo="{repo}"\noracle="manual"\n')
    plan = load_named(d, d.name)
    rec = {"state": state, "engine": "claude", "session": "sid-1", "pane": "%5",
           "worker": worker, "worktree": str(tree), "last_report": "2026-11-27T00:00:00+00:00",
           "last_line": f"PR open: {URL}"}
    if parked:
        rec.update(state="parked", parked={"session": "sid-1", "asks": []})
        rec.pop("worker")
    with store.transaction(d) as doc:
        doc["items"]["a"] = rec
        doc["prs"] = {"org/lib#360": {"state": "OPEN", "items": ["a"], "news": [
            {"at": "2026-11-28T12:00:00+00:00", "line": "akorzan requested changes", "act": True}]}}
    return plan, d


def load_named(d, name):
    from zamu.plan import load as ld
    return ld(d / "plan.toml", name=name)


def launch_world(calls):
    def run(argv):
        calls.append(list(argv))
        if argv[:2] == ["tmux", "new-window"]:
            return 0, "%300\n", ""
        return 0, "", ""
    return engine.World(coord=FakeCoord(live=False), run=run, now=lambda: T0,
                        pane_has_session=lambda p, s: False, pane_exists=lambda p: False)


def test_a_dead_worker_is_relaunched_once_for_its_pr_under_autolaunch(tmp_path):
    plan, d = revivable(tmp_path)
    assert list(engine.revive_for_prs(plan, d)) == ["a"]
    calls = []
    engine.revive(plan, d, config.load(), launch_world(calls), "a",
                  engine.revive_for_prs(plan, d)["a"])
    cmd = [c for c in calls if c[:2] == ["tmux", "new-window"]][0]
    assert "--resume" in " ".join(cmd) and "sid-1" in " ".join(cmd)
    assert "Since your previous session ended, the PR needs you: org/lib#360 akorzan requested changes" in cmd[-1]
    assert engine.revive_for_prs(plan, d) == {}  # never twice for the same news


def test_a_parked_worker_is_resumed_for_its_pr(tmp_path):
    plan, d = revivable(tmp_path, parked=True)
    calls = []
    engine.revive(plan, d, config.load(), launch_world(calls), "a",
                  engine.revive_for_prs(plan, d)["a"])
    cmd = [c for c in calls if c[:2] == ["tmux", "new-window"]][0]
    assert "Since you were parked, the PR needs you" in cmd[-1]


def test_no_restart_without_autolaunch_or_for_a_live_or_finished_worker(tmp_path):
    plan, d = revivable(tmp_path / "1", autolaunch=False)
    assert engine.revive_for_prs(plan, d) == {}
    plan, d = revivable(tmp_path / "2", worker="live")
    assert engine.revive_for_prs(plan, d) == {}


def test_a_full_box_waits_and_the_news_stays_owed(tmp_path, monkeypatch):
    monkeypatch.setenv("ZAMU_MAX_WORKERS", "1")
    plan, d = revivable(tmp_path)
    with store.transaction(d) as doc:  # another live worker holds the only slot
        doc["items"]["b"] = {"state": "running", "worker": "live", "session": "s2", "engine": "claude"}
    (d / "plan.toml").write_text((d / "plan.toml").read_text() +
                                 f'[items.b]\ntitle="B"\nkind="build"\nrepo="{tmp_path / "repo"}"\n'
                                 'oracle="manual"\ntopic="b"\n')
    plan = load_named(d, d.name)
    with pytest.raises(engine.BusyError):
        engine.revive(plan, d, config.load(), launch_world([]), "a",
                      engine.revive_for_prs(plan, d)["a"])
    assert list(engine.revive_for_prs(plan, d)) == ["a"]


def test_the_watcher_restarts_it_and_says_so(tmp_path):
    from zamu import watch
    plan, d = revivable(tmp_path)
    calls = []
    gh = GH(node())

    def base():
        w = launch_world(calls)
        w.oracle_run = gh
        return w
    t = watch.tick(d, config.load(), base, oracles_due=True, notify=False)
    assert [l.split(" (")[0] for l in t.launched] == ["a restarted for its PR"], (t.launched, t.errors)
    t = watch.tick(d, config.load(), base, oracles_due=True, notify=False)
    assert not t.launched


def test_told_then_dead_is_still_restarted_and_a_concurrent_relaunch_is_not_doubled(tmp_path):
    plan, d = revivable(tmp_path)
    with store.transaction(d) as doc:
        doc["prs"]["org/lib#360"]["news"][0]["told"] = ["a"]
    news = engine.revive_for_prs(plan, d)["a"]
    (ln,) = engine.prepare(plan, d, config.load(), launch_world([]), ["a"], relaunch=True,
                           unblocked="x")
    with store.transaction(d) as doc:  # the PM relaunched it by hand meanwhile
        doc["items"]["a"]["worker"] = "starting"
    calls = []
    with pytest.raises(engine.BusyError):
        engine.commit_launch(plan, d, config.load(), launch_world(calls), ln, gated=True)
    assert not [c for c in calls if c[:2] == ["tmux", "new-window"]]
    assert news


def test_a_busy_candidate_does_not_block_the_next(tmp_path, monkeypatch):
    from zamu import watch
    plan, d = revivable(tmp_path)
    (d / "plan.toml").write_text((d / "plan.toml").read_text() +
                                 f'[items.b]\ntitle="B"\nkind="build"\nrepo="{tmp_path / "repo"}"\n'
                                 'oracle="manual"\ntopic="b"\n')
    (tmp_path / "repo" / ".worktrees" / "b").mkdir()
    with store.transaction(d) as doc:
        doc["items"]["b"] = dict(doc["items"]["a"], session="sid-2",
                                 worktree=str(tmp_path / "repo" / ".worktrees" / "b"))
        doc["prs"]["org/lib#360"]["items"] = ["a", "b"]
    real = engine.revive

    def revive(plan, plan_dir, cfg, world, iid, news):
        if iid == "a":
            raise engine.BusyError("codex budget thin")
        return real(plan, plan_dir, cfg, world, iid, news)
    monkeypatch.setattr(engine, "revive", revive)
    monkeypatch.setenv("ZAMU_MAX_WORKERS", "1")
    gh = GH(node())

    def base():
        w = launch_world([])
        w.oracle_run = gh
        return w
    t = watch.tick(d, config.load(), base, oracles_due=True, notify=False)
    assert [l.split(" (")[0] for l in t.launched] == ["b restarted for its PR"], (t.launched, t.errors)
