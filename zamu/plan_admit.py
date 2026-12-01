"""A plan's admit hook: a command the plan names that says whether it may start a worker now.

Box admission and engine budgets are the machine's and the account's. Some rules belong to
one plan only: no new work during the owner's working hours, none while a spend projection
runs past the limit, none while the plan already has too many open pull requests. zamu does
not know those rules; it runs the plan's command and obeys its exit status.

Contract, matching the budget probes: exit 0 admits, 75 means not now, anything else (a
failure to start, a timeout, output that is not one JSON object) means could not look. Unlike
box admission, could not look holds too: the hook exists to prevent spend, so an unknown
answer must not spend. Stdout is optional JSON, `{"reason": "...", "until": "<ISO time>"}`.
"""

from __future__ import annotations

import datetime as dt
import json
import os
import subprocess
import time
from pathlib import Path
from typing import Any, Callable

EXIT_HOLD = 75
DEFAULT_TIMEOUT = 30.0

#: (argv, cwd, timeout seconds, environment) -> (exit status, stdout, stderr). May raise
#: OSError when the command cannot start, or subprocess.TimeoutExpired.
Runner = Callable[[list[str], str, float, "dict[str, str]"], "tuple[int, str, str]"]


def default_run(argv: list[str], cwd: str, timeout: float, env: dict[str, str]) -> tuple[int, str, str]:
    p = subprocess.run(argv, cwd=cwd, env=env, capture_output=True, text=True, timeout=timeout)
    return p.returncode, p.stdout, p.stderr


def argv_for(argv: tuple[str, ...], plan_dir: Path) -> list[str]:
    """`$ZAMU_PLAN_DIR` (or `${ZAMU_PLAN_DIR}`) and a leading `~` expanded; nothing else.

    No shell runs, so quoting means nothing and no other variable is touched.
    """
    out = []
    for a in argv:
        a = a.replace("${ZAMU_PLAN_DIR}", str(plan_dir)).replace("$ZAMU_PLAN_DIR", str(plan_dir))
        out.append(str(Path(a).expanduser()) if a.startswith("~") else a)
    return out


def _parse_time(s: str) -> dt.datetime | None:
    try:
        t = dt.datetime.fromisoformat(s.replace("Z", "+00:00"))
    except (ValueError, AttributeError):
        return None
    return t if t.tzinfo else None


def probe(argv: tuple[str, ...], plan_name: str, plan_dir: Path, timeout: float,
          runner: Runner, now: dt.datetime) -> dict[str, Any]:
    """One reading: verdict admit, held or unknown, with a reason people can read.

    Never raises: anything that goes wrong is an unknown reading, never an admit.
    """
    env = {**os.environ, "ZAMU_PLAN_DIR": str(plan_dir), "ZAMU_PLAN": plan_name}
    started = time.monotonic()

    def reading(verdict: str, reason: str, until: dt.datetime | None = None) -> dict[str, Any]:
        r = {"verdict": verdict, "reason": " ".join(reason.split())[:300], "at": now.isoformat(),
             "took": round(time.monotonic() - started, 2)}
        if until:
            r["until"] = until.isoformat()
        return r

    try:
        rc, out, err = runner(argv_for(argv, plan_dir), str(plan_dir), timeout, env)
    except subprocess.TimeoutExpired:
        return reading("unknown", f"admit hook timed out after {timeout:g}s")
    except Exception as e:  # noqa: BLE001 -- a hook that cannot start is could not look
        return reading("unknown", f"admit hook could not run: {e}")
    data: dict[str, Any] = {}
    if (out or "").strip():
        try:
            data = json.loads(out)
        except ValueError:
            data = None  # type: ignore[assignment]
        if not isinstance(data, dict) or not isinstance(data.get("reason", ""), str):
            return reading("unknown", f"admit hook output is not a JSON object with a string "
                                      f"reason: {out.strip()[:120]}")
    until = None
    if "until" in data:
        until = _parse_time(data["until"]) if isinstance(data["until"], str) else None
        if until is None:
            return reading("unknown", f"admit hook until {data['until']!r} is not an ISO time "
                                      "with a zone")
    reason = data.get("reason", "")
    if rc == 0:
        return reading("admit", reason, until)
    if rc == EXIT_HOLD:
        return reading("held", reason or "the plan's admit hook says not now", until)
    detail = (err or out or "").strip()[:160]
    return reading("unknown", f"admit hook failed (exit {rc})" + (f": {detail}" if detail else ""))


def for_plan(argv: tuple[str, ...], reading: dict[str, Any] | None) -> dict[str, Any] | None:
    """The saved reading if the plan still names the hook that gave it, else None.

    After `admit` is edited, the old hook's answer is not this plan's answer: not for reuse
    under `until`, not on the board, not in a message to the PM.
    """
    return reading if reading and reading.get("argv") == list(argv) else None


def held(reading: dict[str, Any] | None) -> bool:
    """Whether launches wait. Could not look holds, as not now does."""
    return bool(reading) and reading.get("verdict") != "admit"


def describe(reading: dict[str, Any]) -> str:
    """The parenthetical people see: the hook's reason, or why it could not be asked."""
    reason = reading.get("reason", "")
    if reading.get("verdict") == "unknown":
        return f"could not look: {reason}"
    return reason or ("admitted" if reading.get("verdict") == "admit" else "not now")


def current(reading: dict[str, Any] | None, now: dt.datetime) -> bool:
    """A saved reading still standing: held, and its `until` (if any) not yet passed."""
    if not held(reading):
        return False
    until = _parse_time(reading.get("until", "")) if reading else None
    return until is None or now < until
