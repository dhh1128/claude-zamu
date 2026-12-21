"""The session-coord adapter: liveness, the ask queue, and waking the PM.

zamu reuses session-coord for liveness and mail. Liveness in particular took
session-coord eleven review rounds to get right -- pid recycling, tmux server restarts, panes
that hold a different claude than the one recorded -- and a second copy would drift from the
first the day either changed. So a worker is live iff session-coord's own board, which sweeps
stale records by that logic, still lists its session id.

Session liveness and mail go through the `session-coord` command, never its Python, because
the two plugins are installed and upgraded separately. Ask state is read from tagged's repo
queue and the older session-coord queue. A failed tagged read is *could not look* (None),
never an empty answer. A good tagged read is still usable if the supplemental legacy read
fails.

Worker mail is filed without a ring. zamu owns its worker doorbell budget and retries in
`engine.doorbell_pass`, because session-coord's unread-count suppression can hide an unrung
message. Ordinary peer and PM messages continue to use session-coord's own ringing path.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from dataclasses import dataclass, field
from typing import Callable, Sequence

#: argv -> (returncode, stdout, stderr). Raises OSError / TimeoutExpired when it cannot run.
Exec = Callable[[Sequence[str]], "tuple[int, str, str]"]

TIMEOUT = 30.0


def default_exec(argv: Sequence[str]) -> tuple[int, str, str]:
    r = subprocess.run(list(argv), capture_output=True, text=True, timeout=TIMEOUT)
    return r.returncode, r.stdout, r.stderr


def find_session_coord() -> str:
    """The session-coord command. On PATH inside a Claude session; outside one -- the watcher
    under systemd -- found through Claude Code's plugin install record."""
    found = shutil.which("session-coord")
    if found:
        return found
    import os
    p = os.path.expanduser("~/.claude/plugins/installed_plugins.json")
    try:
        with open(p) as f:
            rec = json.load(f)["plugins"]["session-coord@session-coord"][0]
        cand = os.path.join(rec["installPath"], "bin", "session-coord")
        return cand if os.path.exists(cand) else "session-coord"
    except (OSError, KeyError, IndexError, ValueError):
        return "session-coord"


@dataclass
class Coord:
    run: Exec = default_exec
    binary: str = field(default_factory=find_session_coord)
    last_target_row: dict | None = field(default=None, init=False)
    last_rows_by_repo: dict[str, list[dict]] = field(default_factory=dict, init=False)

    def available(self) -> bool:
        return shutil.which(self.binary) is not None or self.run is not default_exec

    def _call(self, argv: Sequence[str]) -> tuple[int, str, str] | None:
        try:
            return self.run([self.binary, *argv])
        except (OSError, subprocess.TimeoutExpired):
            return None

    def live_sessions(self, repo: str) -> set[str] | None:
        """Session ids session-coord considers live in `repo`. None = could not look."""
        rows = self.board(repo)
        return None if rows is None else {str(x.get("session_id", "")) for x in rows}

    def board(self, repo: str) -> list[dict] | None:
        """The swept board, or None when session-coord could not answer reliably."""
        r = self._call(["board", "--repo", repo, "--json"])
        if r is None or r[0] != 0:
            self.last_rows_by_repo.pop(repo, None)
            return None
        try:
            rows = json.loads(r[1] or "[]")
        except json.JSONDecodeError:
            self.last_rows_by_repo.pop(repo, None)
            return None
        if (not isinstance(rows, list) or
                any(not isinstance(x, dict) or not isinstance(x.get("session_id"), str)
                    or not x["session_id"] for x in rows)):
            self.last_rows_by_repo.pop(repo, None)
            return None
        self.last_rows_by_repo[repo] = rows
        return rows

    def live_target(self, repo: str, target: str) -> bool | None:
        """Whether the PM's recorded title, pane or session id is on the board."""
        rows = self.board(repo)
        if rows is None:
            self.last_target_row = None
            return None
        self.last_target_row = next(
            (row for row in rows if target in
             (str(row.get(k, "")) for k in ("title", "pane", "session_id"))), None)
        return self.last_target_row is not None

    def ask_add(self, repo: str, tag: str, kind: str, text: str,
                depends_on: Sequence[str] = ()) -> tuple[bool, str]:
        """File one ask. (True, note) when it is in the queue, including already there."""
        argv = ["ask", "add", "--repo", repo, "--tag", tag, "--kind", kind, "--text", text]
        for d in depends_on:
            argv += ["--depends-on", d]
        r = self._call(argv)
        if r is None:
            return False, "session-coord could not be run"
        rc, out, err = r
        if rc == 0 and f"filed {tag}" in out:
            return True, f"filed {tag}"
        if "already in the queue" in err:
            return True, f"{tag} was already filed"
        # `ask add` outside a git repo prints "not a git repo" and exits 0 having filed
        # nothing. Matching on the confirmation rather than the exit status is what stops that
        # from being recorded as an escalation that happened.
        return False, (err or out).strip() or f"session-coord exited {rc}"

    def ask_dissolve(self, repo: str, tag: str) -> tuple[bool, str]:
        """Close a recovery ask that was made obsolete by a live PM proof."""
        r = self._call(["ask", "dissolve", "--repo", repo, "--tag", tag])
        if r is None:
            return False, "session-coord could not be run"
        rc, out, err = r
        return (rc == 0 and f"dissolved {tag}" in out,
                (out or err).strip() or f"session-coord exited {rc}")

    def msg(self, repo: str, target: str, text: str, worker: bool = False,
            no_ring: bool = False) -> tuple[bool, str]:
        """File mail, optionally asking session-coord to leave ringing to zamu.

        When it does ring, `worker` charges the per-worker budget rather than the PM's. Older
        installations may reject `--no-ring` or `--worker` during argument parsing, before
        filing, so each rejected flag can be removed once without delivering duplicate mail.
        """
        use_worker, use_no_ring = worker, no_ring
        r = None
        # argparse rejects unknown flags before filing. An older plugin can lack either flag;
        # retry each rejected flag once, without risking duplicate mail.
        for _ in range(3):
            argv = ["msg", "--repo", repo]
            if use_worker:
                argv.append("--worker")
            if use_no_ring:
                argv.append("--no-ring")
            r = self._call([*argv, target, text])
            if r is None or r[0] != 2:
                break
            if use_no_ring and _rejects_flag(r[2], "--no-ring"):
                use_no_ring = False
            elif use_worker and _rejects_flag(r[2], "--worker"):
                use_worker = False
            else:
                break
        if r is None:
            return False, "session-coord could not be run"
        rc, out, err = r
        return rc == 0, ((out or err) if rc == 0 else (err or out)).strip()

    def unread_ids(self, repo: str, session: str) -> set[str] | None:
        """Read a recipient's unread id snapshot without acknowledging it."""
        r = self._call(["inbox", "--repo", repo, "--session", session,
                        "--peek", "--ids", "--quiet"])
        if r is None or r[0] != 0:
            return None
        first = r[1].splitlines()[0] if r[1] else ""
        if not first.startswith("#ids "):
            return None
        return set(first[5:].split())

    def open_asks(self, repo: str) -> set[str] | None:
        """Open A/Q items from tagged, plus readable legacy asks; None if tagged fails."""
        try:
            r = self.run(["tagged", "list", "--repo", repo, "--scope", "repo", "--json"])
        except (OSError, subprocess.TimeoutExpired):
            return None
        if r is None or r[0] != 0:
            return None
        try:
            rows = json.loads(r[1])
        except (ValueError, TypeError):
            return None
        if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
            return None
        tags = set()
        for row in rows:
            kind, state = row.get("kind"), row.get("state")
            if kind not in ("A", "Q"):
                continue
            ident = row.get("id")
            if (not isinstance(ident, str) or
                    not re.fullmatch(r"[A-Z0-9]+", ident) or
                    state not in ("open", "acknowledged", "dispositioned", "dissolved")):
                return None
            if state in ("open", "acknowledged"):
                tags.add(f"{kind}-{ident}")
        legacy = self._call(["ask", "list", "--repo", repo])
        if legacy is None or legacy[0] != 0:
            return tags  # tagged answered; legacy cannot veto its open asks
        out = legacy[1].strip()
        if out == "No open asks.":
            return tags
        if not out.startswith("Open asks, in the order they have to happen."):
            return tags
        old = set(re.findall(r"^  \[[AQ]\] ([AQ]-[A-Z0-9]+)(?:\s|$)", out, re.M))
        return tags | old

    def merge_locked(self, repo: str) -> bool | None:
        """Conservatively regard any held merge lock as protecting this worker."""
        r = self._call(["lock", "merge", "--repo", repo, "--status"])
        if r is None or r[0] != 0:
            return None
        out = r[1].strip()
        if out == "merge: free":
            return False
        if out.startswith("merge: held by "):
            return True
        return None


def _rejects_worker_flag(stderr: str) -> bool:
    """argparse's own refusal of the flag, and nothing else. Matching any stderr that mentioned
    `--worker` let an operational error whose text held a path like `/tmp/pr--worker` trigger
    the retry (hostile pass, 2026-11-12)."""
    return _rejects_flag(stderr, "--worker")


def _rejects_flag(stderr: str, flag: str) -> bool:
    for line in stderr.splitlines():
        m = re.match(r"session-coord(?: \w+)?: error: unrecognized arguments: (.*)$", line)
        if m and flag in m.group(1).split():
            return True
    return False

