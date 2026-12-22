"""Watch the pull requests a plan's items rest on, and say when one changes.

zamu watched panes, reports and oracles, and never the PR itself. On 2026-11-28 a reviewer
posted a conditional approval on a PR whose worker had reported `review` and gone idle; nothing
told the worker or the PM, and it sat for three days. This module closes that gap.

Which PRs: every PR URL a worker has put in a report line or its evidence, every `pr:` oracle,
and any `watch_prs` the plan or an item declares -- for as long as the item that owns them is
unfinished. A plan-level PR is watched until it merges or closes.

What counts as a change, relative to the last snapshot stored in `state.json`:
- a review or a conversation comment by anyone except the gh account zamu runs as (which is the
  account workers push and reply with) and except bots (Copilot's boilerplate, CI apps);
- CI on the head turning to failure, or back to success after a failure;
- the head moving to a commit authored by someone else;
- merged, closed unmerged, draft toggled, mergeable turning to conflicting;
- no activity for `pr_stale_days`, once per quiet spell.

Cost: one GraphQL call per repo per pass, once a day by default (`pr_watch_minutes`). The pass hangs off
`pulse`, so the existing watcher schedules it and there is no second loop.

A PR that cannot be read is read again 30 minutes later and reported once if that fails too,
so a single network blip is not news, and then not again until it has been read successfully.
"""

from __future__ import annotations

import datetime as dt
import json
import re
import subprocess
from typing import Any, Iterable

from . import oracles

PR_IN_TEXT = re.compile(r"https://github\.com/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)/pull/(\d+)")
FAIL_THRESHOLD = 2
#: After a first failed read, look again this soon rather than a whole cadence later.
RETRY_AFTER = dt.timedelta(minutes=30)
BOT_LOGINS = {"copilot-pull-request-reviewer", "copilot", "github-actions"}

FIELDS = """state isDraft mergeable updatedAt
 commits(last:1){nodes{commit{oid author{user{login}} statusCheckRollup{state}}}}
 reviews(last:50){nodes{id state submittedAt author{login __typename} comments{totalCount}}}
 comments(last:50){nodes{id createdAt author{login __typename}}}"""


def ref(spec: str) -> str | None:
    """`owner/repo#N` for a PR URL or short form, else None."""
    s = spec.strip()
    m = oracles.PR_URL.match(s) or oracles.PR_SHORT.match(s)
    return f"{m.group(1).lower()}#{m.group(2)}" if m else None


def refs_in(text: str) -> list[str]:
    # GitHub names are case-insensitive; one spelling per PR keeps one record and one tell.
    return [f"{m.group(1).lower()}#{m.group(2)}" for m in PR_IN_TEXT.finditer(text or "")]


def split(r: str) -> tuple[str, int]:
    repo, _, num = r.rpartition("#")
    return repo, int(num)


def watched(plan, doc: dict[str, Any], sts: dict[str, str]) -> dict[str, list[str]]:
    """ref -> owning item ids; an empty list means the plan itself watches it."""
    out: dict[str, list[str]] = {}
    for iid, it in plan.items.items():
        if sts.get(iid) in ("done", "abandoned") or it.pinned:
            continue
        rec = doc.get("items", {}).get(iid, {})
        refs = [ref(s.partition(":")[2]) for s in it.oracle if s.strip().startswith("pr:")]
        refs += list(rec.get("prs", [])) + [ref(s) for s in it.watch_prs]
        # Reports filed before zamu collected `prs` still carry their URL in the last line
        # and the evidence, so read those too rather than wait for the worker's next report.
        refs += refs_in(rec.get("last_line", ""))
        refs += [r for e in rec.get("evidence", []) if isinstance(e, dict)
                 for r in refs_in(str(e.get("ref", "")))]
        for r in refs:
            if r and iid not in out.setdefault(r, []):
                out[r].append(iid)
    prs = doc.get("prs", {})
    for spec in plan.watch_prs:
        r = ref(spec)
        if r and r not in out and prs.get(r, {}).get("state") not in ("MERGED", "CLOSED"):
            out[r] = []
    return out


def query(numbers: Iterable[int]) -> str:
    parts = " ".join(f"p{n}: pullRequest(number:{n}){{{FIELDS}}}" for n in sorted(set(numbers)))
    return ("query($owner:String!,$name:String!){viewer{login} "
            f"repository(owner:$owner,name:$name){{{parts}}}}}")


def fetch(repo: str, numbers: list[int], run: oracles.Runner,
          cwd: str = "") -> tuple[str, dict[int, dict | str]]:
    """(viewer login, number -> raw PR node or a reason it could not be read)."""
    owner, _, name = repo.partition("/")
    argv = ["gh", "api", "graphql", "-f", f"query={query(numbers)}",
            "-f", f"owner={owner}", "-f", f"name={name}"]
    try:
        rc, out = run(argv, cwd, oracles.CMD_TIMEOUT)
    except (OSError, subprocess.TimeoutExpired) as e:
        return "", {n: f"could not run gh: {e.__class__.__name__}" for n in numbers}
    try:
        body = json.loads(out or "")
    except ValueError:
        return "", {n: f"gh exited {rc} with no readable answer" for n in numbers}
    body = body if isinstance(body, dict) else {}
    data = body.get("data") if isinstance(body.get("data"), dict) else {}
    errors = body.get("errors") if isinstance(body.get("errors"), list) else []
    errs = "; ".join(str(e.get("message")) for e in errors if isinstance(e, dict))[:160]
    repo_node = data.get("repository")
    if not isinstance(repo_node, dict):
        why = errs or f"gh exited {rc}"
        return "", {n: f"repository unreadable: {why}" for n in numbers}
    viewer = (data.get("viewer") or {}).get("login", "") if isinstance(data.get("viewer"), dict) else ""
    if not viewer:
        # Without it the worker's own replies would read as a reviewer's.
        return "", {n: "gh did not say which account it runs as" for n in numbers}
    return viewer, {n: repo_node[f"p{n}"] if isinstance(repo_node.get(f"p{n}"), dict)
                    else f"PR unreadable: {errs or 'not found'}" for n in numbers}


def _is_bot(author: dict | None) -> bool:
    if not author:
        return True  # a deleted account ("ghost") has no login; nothing to act on from it
    login = (author.get("login") or "").lower()
    return (author.get("__typename") == "Bot" or login.endswith("[bot]")
            or login in BOT_LOGINS)


def snapshot(node: dict) -> dict[str, Any]:
    commit = ((node.get("commits") or {}).get("nodes") or [{}])[-1].get("commit") or {}
    events = []
    for rv in (node.get("reviews") or {}).get("nodes") or []:
        if rv.get("state") in ("PENDING", "DISMISSED"):
            continue
        n = (rv.get("comments") or {}).get("totalCount", 0)
        verb = {"APPROVED": "approved", "CHANGES_REQUESTED": "requested changes"}.get(
            rv.get("state"), "reviewed")
        if not rv.get("id"):
            continue
        events.append({"id": rv["id"], "at": rv.get("submittedAt") or "", "author": rv.get("author"),
                       "what": verb + (f" with {n} inline comment{'s' if n != 1 else ''}" if n else "")})
    for c in (node.get("comments") or {}).get("nodes") or []:
        if not c.get("id"):
            continue
        events.append({"id": c["id"], "at": c.get("createdAt") or "", "author": c.get("author"),
                       "what": "commented"})
    return {
        "state": node.get("state", ""),
        "draft": bool(node.get("isDraft")),
        "mergeable": node.get("mergeable", ""),
        "updated": node.get("updatedAt", ""),
        "head": commit.get("oid", ""),
        "head_author": ((commit.get("author") or {}).get("user") or {}).get("login", ""),
        "ci": ((commit.get("statusCheckRollup") or {}).get("state") or ""),
        "events": events,
    }


def _parse(s: str) -> dt.datetime | None:
    try:
        return dt.datetime.fromisoformat(s.replace("Z", "+00:00"))
    except (ValueError, AttributeError):
        return None


def changes(old: dict[str, Any] | None, new: dict[str, Any], viewer: str,
            since: dt.datetime | None, now: dt.datetime,
            stale_days: float) -> tuple[list[tuple[str, bool]], dict[str, Any]]:
    """([(phrase, worker should act)], the record to store). `old` None means first sight.

    On first sight the record becomes the baseline, and only what is already actionable is
    said: reviews and comments newer than `since` (the owning item's last report), failing CI,
    a conflict, or a PR already merged or closed.
    """
    first = old is None
    old = old or {}
    out: list[tuple[str, bool]] = []
    seen = set(old.get("seen", []))
    fresh = []
    for e in new["events"]:
        if e["id"] in seen:
            continue
        seen.add(e["id"])
        if _is_bot(e["author"]) or (viewer and e["author"].get("login") == viewer):
            continue
        at = _parse(e["at"])
        if first and (since is None or at is None or at <= since):
            continue
        fresh.append(e)
    for e in sorted(fresh, key=lambda e: e["at"]):
        out.append((f"{e['author'].get('login') or 'someone'} {e['what']}", True))

    state = new["state"]
    if state != old.get("state") and (not first or state != "OPEN"):
        if state == "MERGED":
            out.append(("merged", False))
        elif state == "CLOSED":
            out.append(("closed without merging", True))
        elif state == "OPEN" and old.get("state"):
            out.append(("reopened", True))
    if not first and "draft" in old and new["draft"] != old["draft"]:
        out.append(("turned back to draft" if new["draft"] else "marked ready for review", False))
    if state == "OPEN":
        if new["mergeable"] == "CONFLICTING" and old.get("mergeable") != "CONFLICTING":
            out.append(("conflicts with its base", True))
        if (not first and new["head"] and old.get("head") and new["head"] != old["head"]
                and new["head_author"] and new["head_author"] != viewer):
            bot = _is_bot({"login": new["head_author"]})
            out.append((f"head moved to {new['head'][:8]} by {new['head_author']}", not bot))
        ci_old = old.get("ci", "")
        if new["ci"] in ("FAILURE", "ERROR") and (ci_old != new["ci"] or new["head"] != old.get("head")):
            out.append((f"CI failing on {new['head'][:8]}", True))
        elif new["ci"] == "SUCCESS" and ci_old in ("FAILURE", "ERROR") and not first:
            out.append(("CI green again", False))

    rec = {k: new[k] for k in ("state", "draft", "updated", "head", "head_author")}
    # UNKNOWN and PENDING are not observations; keep the last real one so a flicker is not news.
    rec["mergeable"] = new["mergeable"] if new["mergeable"] != "UNKNOWN" else old.get("mergeable", "")
    rec["ci"] = (new["ci"] if new["ci"] not in ("PENDING", "EXPECTED", "")
                 else (old.get("ci", "") if new["head"] == old.get("head") else ""))
    # The query returns the newest 25 of each kind, so an id that left the window never returns;
    # keeping exactly the current window's ids is both complete and bounded.
    rec["seen"] = sorted(e["id"] for e in new["events"])
    rec["stale_said"] = old.get("stale_said", "") if new["updated"] == old.get("updated") else ""
    upd = _parse(new["updated"])
    if (state == "OPEN" and upd and stale_days > 0 and not rec["stale_said"]
            and now - upd >= dt.timedelta(days=stale_days)):
        days = int((now - upd).total_seconds() // 86400)
        out.append((f"no activity for {days}d", False))
        rec["stale_said"] = new["updated"]
    return out, rec


# --- the pass, as pulse runs it -------------------------------------------------------------

FIRST_SIGHT_LOOKBACK = dt.timedelta(hours=24)


def due(doc: dict[str, Any], minutes: float, now: dt.datetime) -> bool:
    watch = doc.get("pr_watch", {})
    last = _parse(watch.get("last_pass", ""))
    retry = _parse(watch.get("retry_at", ""))
    return (last is None or now - last >= dt.timedelta(minutes=minutes)
            or (retry is not None and now >= retry))


def unread(plan, doc: dict[str, Any], sts: dict[str, str]) -> bool:
    """A newly watched PR is read at the next oracle pass, not a whole cadence later."""
    prs = doc.get("prs", {})
    return any(r not in prs for r in watched(plan, doc, sts))


def read_all(plan, doc: dict[str, Any], sts: dict[str, str], run: oracles.Runner,
             cwd: str) -> dict[str, Any]:
    """Outside the plan lock: one query per repo. Returns what `apply` needs."""
    owners = watched(plan, doc, sts)
    plan_refs = {r for spec in plan.watch_prs if (r := ref(spec))}
    by_repo: dict[str, list[int]] = {}
    for r in owners:
        repo, num = split(r)
        by_repo.setdefault(repo, []).append(num)
    results: dict[str, tuple[str, dict | str]] = {}
    for repo, nums in sorted(by_repo.items()):
        viewer, got = fetch(repo, nums, run, cwd)
        for n, v in got.items():
            results[f"{repo}#{n}"] = (viewer, v)
    return {"owners": owners, "results": results, "plan_refs": plan_refs}


def _last_report(doc: dict[str, Any], iid: str) -> dt.datetime | None:
    return _parse(doc.get("items", {}).get(iid, {}).get("last_report"))


def pending(n: dict, iid: str, doc: dict[str, Any]) -> bool:
    """Whether item `iid` (or the plan, for "") still owes attention to this piece of news."""
    if not n.get("act") or n.get("acked") or iid in n.get("acked_by", []):
        return False
    if not iid:
        return True
    last, at = _last_report(doc, iid), _parse(n.get("at"))
    return not (last and at and last > at)


def apply(doc: dict[str, Any], reads: dict[str, Any], now: dt.datetime, stale_days: float,
          iso: str) -> tuple[list[str], list[tuple[str, str]], list[tuple[str, str, str, str]]]:
    """Inside the plan lock. Returns (change lines, [(item or "", event line)],
    [(ref, item, news time, phrase)] still owed to a worker that has not been told).

    The last list covers every untold piece of news, not just this pass's, so a tell that
    failed is retried on the next pass rather than forgotten.
    """
    prs = doc.setdefault("prs", {})
    plan_refs = reads.get("plan_refs", set())
    out: list[str] = []
    events: list[tuple[str, str]] = []
    for r, (viewer, got) in reads["results"].items():
        items = reads["owners"].get(r, [])
        who = ",".join(items) or "plan"
        old = prs.get(r)
        base = None if old is None or "state" not in old else old
        if not isinstance(got, str):
            try:
                # The oldest owner's view: news any owner has not seen must survive first sight.
                since = min([_last_report(doc, i) or now - FIRST_SIGHT_LOOKBACK for i in items]
                            or [now - FIRST_SIGHT_LOOKBACK])
                phrases, rec = changes(base, snapshot(got), viewer, since, now, stale_days)
            except (KeyError, TypeError, AttributeError, ValueError, IndexError) as e:
                got = f"unexpected answer from GitHub: {e.__class__.__name__}: {e}"[:160]
        if isinstance(got, str):
            rec = prs.setdefault(r, {})
            rec["items"] = items
            rec["fails"] = rec.get("fails", 0) + 1
            rec["unreadable"] = got
            if rec["fails"] >= FAIL_THRESHOLD and not rec.get("unreadable_said"):
                rec["unreadable_said"] = iso
                out.append(f"{who}: PR {r} unreadable: {got}")
                events += [(i, f"PR {r} unreadable: {got}") for i in items or [""]]
            continue
        rec["items"] = items
        rec["checked"] = iso
        # An item completion can hand this PR to the plan-level watch. Its earlier news was
        # already delivered under that same PR ref; it must not become fresh plan attention.
        handoff = bool(old and old.get("items") and not items and r in plan_refs)
        news = [dict(n, acked=True) if handoff else n for n in (old or {}).get("news", [])]
        for phrase, should_act in phrases:
            out.append(f"{who}: PR {r} {phrase}")
            events += [(i, f"PR {r} {phrase}") for i in items or [""]]
            # The time zamu learned of it, not the review's: a worker report in between does not
            # show the worker saw it, so only a report after this point clears it.
            news.append({"at": iso, "line": phrase, "act": should_act})
        # Keep the newest ten, and anything still owed to someone however old.
        rec["news"] = [n for k, n in enumerate(news) if k >= len(news) - 10
                       or any(pending(n, i, doc) for i in items or [""])]
        prs[r] = rec
    for r in [r for r, rec in prs.items() if rec.get("items") and r not in reads["owners"]]:
        if r in plan_refs and prs[r].get("state") in ("MERGED", "CLOSED"):
            prs[r]["items"] = []  # terminal plan watch: retain its PR-keyed history
        else:
            del prs[r]  # its items finished and the plan does not retain this PR
    watch = doc.setdefault("pr_watch", {})
    watch["last_pass"] = iso
    # One quick second look confirms a failure without waiting a full day; a blip clears there.
    if any(rec.get("fails") == 1 for r, rec in prs.items() if r in reads["results"]):
        watch["retry_at"] = (now + RETRY_AFTER).isoformat()
    else:
        watch.pop("retry_at", None)
    return out, events, owed(doc, reads["owners"])


def owed(doc: dict[str, Any], owners: dict[str, list[str]],
         *, unrevived: bool = False) -> list[tuple[str, str, str, str]]:
    """[(ref, item, news time, phrase)] a worker should act on and has not been told.

    With `unrevived`: news not yet acted on (told or not) that has not already restarted that
    item's worker. A tell proves delivery, not that a worker that then died did the work."""
    prs = doc.get("prs", {})
    return [(r, iid, n["at"], n["line"])
            for r, items in owners.items() for iid in items
            for n in prs.get(r, {}).get("news", [])
            if pending(n, iid, doc)
            and iid not in n.get("revived" if unrevived else "told", [])]


def mark_revived(doc: dict[str, Any], entries: list[tuple[str, str, str, str]]) -> None:
    """One restart per piece of news, so a worker that dies again does not loop."""
    for r, iid, at, line in entries:
        for n in doc.get("prs", {}).get(r, {}).get("news", []):
            if n.get("at") == at and n.get("line") == line and iid not in n.get("revived", []):
                n.setdefault("revived", []).append(iid)


def mark_told(doc: dict[str, Any], told: list[tuple[str, str, str, str]]) -> None:
    """Record delivery for exactly the news that was in the message, item by item."""
    for r, iid, at, line in told:
        for n in doc.get("prs", {}).get(r, {}).get("news", []):
            if n.get("at") == at and n.get("line") == line:
                if iid not in n.setdefault("told", []):
                    n["told"].append(iid)


def attention(plan, doc: dict[str, Any], sts: dict[str, str]) -> list[str]:
    watching = watched(plan, doc, sts)
    lines = []
    for r, rec in sorted(doc.get("prs", {}).items()):
        if r not in watching:
            continue
        items = watching[r]
        head = f"{','.join(items)}: PR {r}" if items else f"PR {r}"
        if rec.get("unreadable_said") and rec.get("unreadable"):
            lines.append(f"{head} unreadable: {rec['unreadable'][:90]}")
        owners = items or [""]
        news = [n for n in rec.get("news", []) if any(pending(n, i, doc) for i in owners)]
        if not news:
            continue
        what = "; ".join(n["line"] for n in news[-3:])
        untold = sorted({i for n in news for i in items
                         if pending(n, i, doc) and i not in n.get("told", [])})
        if not items:
            tail = f"`zamu prs --ack {r}` once handled"
        elif untold:
            tail = "tell its worker" if len(items) == 1 else f"tell {','.join(untold)}"
        else:
            tail = "worker told"
        lines.append(f"{head} {what}; {tail}")
    return lines


def ack(doc: dict[str, Any], target: str) -> int:
    """Take handled news off the board: a PR ref or `all` for everyone, an item id for that
    item only. Returns how many pieces of news it touched."""
    n = 0
    want = ref(target) or target
    for r, rec in doc.get("prs", {}).items():
        for item in rec.get("news", []):
            if not item.get("act") or item.get("acked"):
                continue
            if want in ("all", r):
                item["acked"] = True
                n += 1
            elif want in rec.get("items", []) and want not in item.get("acked_by", []):
                item.setdefault("acked_by", []).append(want)
                n += 1
    return n


def listing(plan, doc: dict[str, Any], sts: dict[str, str]) -> list[str]:
    """One line per watched PR: what zamu last saw, and any change not yet taken up."""
    prs = doc.get("prs", {})
    out = []
    for r, items in sorted(watched(plan, doc, sts).items()):
        rec = prs.get(r, {})
        who = ",".join(items) or "plan"
        if "state" not in rec:
            seen = f"unreadable: {rec['unreadable'][:80]}" if rec.get("unreadable") else "not read yet"
        else:
            bits = [rec["state"].lower()] + (["draft"] if rec.get("draft") else [])
            bits += [f"ci {rec['ci'].lower()}"] if rec.get("ci") else []
            bits += ["conflicting"] if rec.get("mergeable") == "CONFLICTING" else []
            seen = " ".join(bits) + f", checked {rec.get('checked', '?')}"
        news = [n for n in rec.get("news", []) if any(pending(n, i, doc) for i in items or [""])]
        tail = ("; open: " + "; ".join(n["line"] for n in news[-3:])) if news else ""
        out.append(f"{r}  ({who})  {seen}{tail}")
    return out
