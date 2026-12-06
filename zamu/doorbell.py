"""Recognize only the constant doorbell in a visible Codex composer."""

from __future__ import annotations

import re

DOORBELL = " >>> session-coord inbox"
ANSI = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\))")
CODEX_BUSY = re.compile(r"^•\s+(?:Working|Waiting for background terminal)\b")
CODEX_OUTPUT = re.compile(r"^•\s+(?:Ran|Exited|Worked for)\b")
SPINNER = re.compile(r"[\u2800-\u28ff◐◑◒◓⟳]")


def _status_before(lines: list[str], prompt: int) -> tuple[bool, str]:
    """Return whether the visible tail may still be working and its decisive line."""
    for raw in reversed(lines[:prompt]):
        line = raw.strip()
        if not line:
            continue
        if CODEX_BUSY.match(line) or SPINNER.search(line) or "esc to interrupt" in line:
            return True, line
        if line.startswith(("└", "↳", "Tip:")):
            continue
        if CODEX_OUTPUT.match(line) or line.startswith("Worked for "):
            return False, line
        if line.startswith((">_ OpenAI Codex", "~/")):
            return False, line  # startup chrome, before any work has appeared
        if raw.startswith(("  ", "\t")):
            continue  # wrapped output or status detail; find its bullet above
        return True, line
    return False, ""


def working_line(capture: str | None) -> str:
    """The last visible line that kept a Codex composer from being called idle."""
    if capture is None:
        return ""
    lines = [ANSI.sub("", line).rstrip() for line in capture.splitlines()]
    for i in range(len(lines) - 1, -1, -1):
        if lines[i].strip().startswith("›"):
            busy, line = _status_before(lines, i)
            return line[:120] if busy else ""
    return ""


def composer(capture: str | None) -> str | None:
    """Return exact, empty, other, working, or None when no usable composer is visible."""
    if capture is None:
        return None
    lines = [ANSI.sub("", line).rstrip() for line in capture.splitlines()]
    for i in range(len(lines) - 1, -1, -1):
        line = lines[i].strip()
        if not line.startswith("›"):
            continue
        if _status_before(lines, i)[0]:
            return "working"
        value = line[1:].strip()
        if value == DOORBELL.strip():
            return "exact"
        if value == "Ask Codex to do anything":
            return "empty"
        if not value:
            return None
        return "other"
    return None


def claude_composer(capture: str | None) -> str | None:
    """Accept a visible blank Claude prompt or its dim suggestion as idle."""
    if capture is None:
        return None
    for raw in reversed(capture.splitlines()):
        line = ANSI.sub("", raw).strip(" │┃║╭╮╰╯─")
        if not line.startswith("❯"):
            continue
        value = line[1:].strip()
        if value == DOORBELL.strip():
            return "exact"
        if not value or ("\x1b[2m" in raw and value.startswith(("Try ", "Ask Claude"))):
            return "empty"
        return "other"
    return None
