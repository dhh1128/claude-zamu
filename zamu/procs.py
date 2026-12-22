"""Processes a worker left behind: orphans, hangs, and runs in worktrees that no longer exist.

A worker can be live by every test zamu has and still be leaving damage behind. On the first
real plan (2026-10-12), a worker handed its test loop to Codex; Codex exited and left three full
pytest-xdist suites hung for 45 minutes at 0% CPU in the worker's worktree, still holding ports,
and the worker read as live throughout. A sweep then found two test processes idle for ten days
in a worktree deleted at merge. Nobody had looked, because nothing pointed anyone there.

What is checked, all without reading a transcript:

- a process whose working directory is inside a worker's worktree and whose parent is the
  init process or a subreaper (`systemd --user`): an orphan, its starter gone;
- one whose working directory has been deleted, which under `.worktrees/` means a worktree
  removed while something still ran in it;
- and whether it is at least the configured idle interval old, with CPU unchanged for that
  interval across pulses.

Idleness alone is not a finding. A worker's own claude, its shell and its helpers sit in the
worktree at 0% CPU whenever it waits, and flagging them would bury the real cases. Claude
Code's reparented snapshot shells are also excluded: they are intentional background work.

zamu reports these. It kills only with `reap --go`, and only a process that is orphaned,
outside every tmux pane, not a claude, and in a deleted directory or under an item that is done
or abandoned. Everything else is the worker's to clean up, because killing a test run a live
worker is waiting on is worse than leaving it.

A deleted directory is not by itself a reason to kill. The first version treated it as one,
and foreman1 caught it before it fired: a live interactive Claude session whose cwd was a
removed worktree would have been killed (2026-10-12). Being in a pane, or being claude, now
forbids reaping outright.

Linux only (/proc). Elsewhere the scan answers None -- could not look -- and nothing is flagged.
"""

from __future__ import annotations

import os
import re
import signal
import time
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Iterable, Mapping

DELETED = " (deleted)"


@dataclass(frozen=True)
class Proc:
    pid: int
    ppid: int
    cwd: str            # with " (deleted)" appended by the kernel when the directory is gone
    cpu: int            # utime + stime, in clock ticks
    start: int          # start time in ticks since boot: with pid, the process's identity
    cmd: str
    parent_cmd: str = ""
    age_minutes: float = 0.0
    rss_bytes: int = 0
    cpu_pct: float = 0.0
    environ: str | None = field(default="", repr=False, compare=False)  # None: could not read

    @property
    def deleted(self) -> bool:
        return self.cwd.endswith(DELETED)

    @property
    def path(self) -> str:
        return self.cwd[: -len(DELETED)] if self.deleted else self.cwd

    @property
    def orphan(self) -> bool:
        return self.ppid == 1 or self.parent_cmd in ("systemd", "init")

    @property
    def key(self) -> str:
        return f"{self.pid}:{self.start}"


def under(path: str, root: str) -> bool:
    root = root.rstrip("/")
    return path == root or path.startswith(root + "/")


@dataclass(frozen=True)
class Finding:
    proc: Proc
    item: str           # owning item, or "" when it belongs to no item in the plan
    why: tuple[str, ...]
    reapable: bool      # true only when no live worker can be waiting on it
    owner_plan: str = ""  # proven by a worker identity or this plan's recorded worktree


WORKER_TOKEN = re.compile(r"(?:^|\s)zamu-worker:([^\s'\"]+)")
SESSION_ID = re.compile(r"(?:^|\s)--session-id\s+([^\s'\"]+)")


def worker_id(p: Proc) -> str:
    """The explicit worker identity in a wrapper or Claude command, if present."""
    match = WORKER_TOKEN.search(p.cmd) or SESSION_ID.search(p.cmd)
    return match.group(1) if match else ""


def is_claude_background_shell(p: Proc) -> bool:
    return (p.cmd.startswith(("bash -c ", "/bin/bash -c "))
            and "source " in p.cmd and ".claude/shell-snapshots/snapshot-bash-" in p.cmd)


def is_ssh_controlmaster_mux(p: Proc) -> bool:
    """An idle OpenSSH multiplexing master, identified by its process title."""
    return p.cmd.startswith("ssh: ") and p.cmd.endswith(" [mux]")


def protected_pids(procs: Iterable[Proc], roots: Iterable[int]) -> set[int]:
    """Every process at or below the given roots -- tmux pane processes -- plus every claude.
    Nothing in this set is ever reaped."""
    ps = list(procs)
    kids: dict[int, list[int]] = {}
    for p in ps:
        kids.setdefault(p.ppid, []).append(p.pid)
    out: set[int] = set()
    todo = list(roots)
    while todo:
        pid = todo.pop()
        if pid in out:
            continue
        out.add(pid)
        todo.extend(kids.get(pid, []))
    out.update(p.pid for p in ps if is_claude(p))
    return out


def is_claude(p: Proc) -> bool:
    first = p.cmd.split(" ", 1)[0] if p.cmd else ""
    return first.rsplit("/", 1)[-1] == "claude"


def claim_roots(procs: Iterable[Proc], claims: Mapping[str, object]) -> dict[str, str]:
    """Map each live descendant's pid:start key to its closest claimed ancestor's key."""
    ps = list(procs)
    by_pid = {p.pid: p for p in ps}
    roots = {}
    for p in ps:
        child_key = p.key
        seen = set()
        while p.pid not in seen:
            seen.add(p.pid)
            if p.key in claims:
                roots[child_key] = p.key
                break
            parent = by_pid.get(p.ppid)
            if parent is None:
                break
            p = parent
    return roots


def analyse(procs: Iterable[Proc], trees: Mapping[str, tuple[str, str]],
            previous: Mapping[str, dict], now: float, idle_minutes: float,
            own_pids: Iterable[int] = (), protected: Iterable[int] | None = None,
            identities: Mapping[str, tuple[str, str, str]] | None = None,
            plan_name: str = "",
            pane_owners: Mapping[int, tuple[str, str, str]] | None = None,
            claims: Mapping[str, tuple[str, str, str]] | None = None) -> list[Finding]:
    """Find aged idle processes with orphaned or deleted worktrees.

    `protected` is `protected_pids(...)`; None means the panes could not be listed, and then
    nothing is reapable. `trees` maps worktrees to (item, state). `previous` remembers when
    CPU last moved. `identities` maps explicit worker ids to (plan, item, state).
    """
    ps = list(procs)
    by_pid = {p.pid: p for p in ps}
    known = identities or {}
    panes = pane_owners or {}
    claimed = claims or {}
    claimed_roots = claim_roots(ps, claimed)
    sessions = [(key[len("session:"):], identity) for key, identity in known.items()
                if key.startswith("session:")]
    session_cache: dict[str, tuple[str, str, str] | None] = {}

    def session_identity(p: Proc) -> tuple[str, str, str] | None:
        # Only session ids get a loose argv/environment match. Worker ids may be short words
        # and are recognized only in their explicit zamu-worker token.
        if p.key in session_cache:
            return session_cache[p.key]
        environ = p.environ or ""
        for sid, identity in sessions:
            if sid not in p.cmd and sid not in environ:
                continue
            pattern = rf"(?<![\w-]){re.escape(sid)}(?![\w-])"
            if ((sid in p.cmd and re.search(pattern, p.cmd)) or
                    (sid in environ and re.search(pattern, environ))):
                session_cache[p.key] = identity
                return identity
        session_cache[p.key] = None
        return None

    def worker_identity(p: Proc) -> tuple[tuple[str, str, str] | None, bool]:
        """Use the closest known worker identity in this process's ancestry."""
        seen = set()
        claim_identity = claimed.get(claimed_roots.get(p.key, ""))
        first = True
        while p.pid not in seen:
            seen.add(p.pid)
            identity = known.get(worker_id(p)) or session_identity(p) or panes.get(p.pid)
            if identity:
                return identity, False
            if p.environ is None:
                return claim_identity, first and claim_identity is None
            parent = by_pid.get(p.ppid)
            if parent is None:
                break
            p = parent
            first = False
        return claim_identity, False

    skip = set(own_pids)
    guard = set(protected) if protected is not None else None
    out = []
    for p in ps:
        if p.pid in skip or is_claude_background_shell(p):
            continue
        identity, uncertain = worker_identity(p)
        if uncertain:
            continue
        if identity and identity[0] != plan_name:
            continue
        if identity and identity[2] in ("live", "unknown", "starting", "parked"):
            continue
        claim_identity = claimed.get(claimed_roots.get(p.key, ""))
        stale_claim = bool(claim_identity and identity == claim_identity)
        owner = next(((item, st) for root, (item, st) in trees.items() if under(p.path, root)),
                     None)
        if identity:
            owner = identity[1], identity[2]
        in_worktrees = "/.worktrees/" in p.path + "/"
        if owner is None and not (p.deleted and in_worktrees) and not stale_claim:
            continue
        prev = previous.get(p.key)
        idle = prev and prev.get("cpu") == p.cpu and now - prev.get("since", now) >= idle_minutes * 60
        if not stale_claim and (p.age_minutes < idle_minutes or not idle):
            continue
        why = []
        if stale_claim:
            why.append("its claiming worker is gone")
        if p.deleted:
            why.append("its directory was deleted")
        if p.orphan and owner is not None:
            why.append("orphaned")
        if not why:
            continue
        if idle:
            why.append(f"idle {int((now - prev['since']) // 60)}m")
        item, st = owner if owner else ("", "")
        reapable = (guard is not None and p.pid not in guard and p.orphan and not is_claude(p)
                    and (p.deleted or st in ("done", "abandoned", "dead", "retired")))
        owner_plan = identity[0] if identity else plan_name if owner else ""
        out.append(Finding(p, item, tuple(why), reapable, owner_plan))
    return out


def next_cpu_record(procs: Iterable[Proc], previous: Mapping[str, dict], now: float,
                    trees: Mapping[str, tuple[str, str]],
                    claims: Mapping[str, object] | None = None) -> dict[str, dict]:
    """What to remember for the next pulse: when each watched process's CPU last moved."""
    ps = list(procs)
    claimed_keys = claim_roots(ps, claims or {})
    rec = {}
    for p in ps:
        if not (p.key in claimed_keys or any(under(p.path, r) for r in trees)
                or (p.deleted and "/.worktrees/" in p.path)):
            continue
        prev = previous.get(p.key)
        since = prev["since"] if prev and prev.get("cpu") == p.cpu else now
        rec[p.key] = {"cpu": p.cpu, "since": since}
    return rec


# --- the adapter --------------------------------------------------------------------------

def scan(proc_root: str = "/proc") -> list[Proc] | None:
    """Every readable process. None when /proc is absent: could not look."""
    root = Path(proc_root)
    if not root.is_dir():
        return None
    try:
        uptime = float((root / "uptime").read_text().split()[0])
        ticks = os.sysconf("SC_CLK_TCK")
    except (OSError, ValueError, IndexError):
        return None
    raw = {}
    try:
        entries = list(root.iterdir())
    except OSError:
        return None
    for d in entries:
        if not d.name.isdigit():
            continue
        try:
            stat = (d / "stat").read_text()
            cwd = os.readlink(d / "cwd")
            cmd = (d / "cmdline").read_bytes().replace(b"\0", b" ").decode(errors="replace").strip()
            rss_pages = int((d / "statm").read_text().split()[1])
        except (OSError, ValueError, IndexError):
            continue  # gone, or another user's: not ours to judge
        try:
            environ = (d / "environ").read_bytes().replace(b"\0", b" ").decode(errors="replace")
        except OSError:
            environ = None
        # comm can contain spaces and parentheses; the fields after the LAST ')' are fixed.
        head, _, rest = stat.rpartition(")")
        f = rest.split()
        try:
            raw[int(d.name)] = (int(f[1]), cwd, int(f[11]) + int(f[12]), int(f[19]), cmd,
                                head.partition("(")[2], rss_pages * os.sysconf("SC_PAGE_SIZE"), environ)
        except (IndexError, ValueError):
            continue
    return [Proc(pid, ppid, cwd, cpu, start, cmd, raw.get(ppid, (0, "", 0, 0, "", "", 0))[5],
                 max(0.0, (uptime - start / ticks) / 60), rss,
                 round(100 * cpu / max(uptime * ticks - start, 1), 1), environ)
            for pid, (ppid, cwd, cpu, start, cmd, _comm, rss, environ) in raw.items()]


def sample_cpu(interval: float = 0.15) -> list[Proc] | None:
    """One short CPU interval for the portfolio, with RSS from the later snapshot."""
    before = scan()
    if before is None:
        return None
    start = time.monotonic()
    time.sleep(interval)
    after = scan()
    if after is None:
        return None
    elapsed = time.monotonic() - start
    ticks = os.sysconf("SC_CLK_TCK")
    prior = {p.key: p for p in before}
    return [replace(p, cpu_pct=round(100 * max(p.cpu - prior[p.key].cpu, 0) / (ticks * elapsed), 1))
            if p.key in prior else p for p in after]


def kill(p: Proc, grace: float = 5.0) -> str:
    """TERM, then KILL after `grace` seconds -- only if the pid is still the same process."""
    def same() -> bool:
        cur = {q.pid: q for q in (scan() or [])}.get(p.pid)
        return cur is not None and cur.start == p.start
    if not same():
        return f"{p.pid} already gone"
    try:
        os.kill(p.pid, signal.SIGTERM)
    except ProcessLookupError:
        return f"{p.pid} already gone"
    deadline = time.monotonic() + grace
    while time.monotonic() < deadline:
        if not same():
            return f"{p.pid} terminated"
        time.sleep(0.1)
    try:
        os.kill(p.pid, signal.SIGKILL)
    except ProcessLookupError:
        return f"{p.pid} terminated"
    return f"{p.pid} killed"
