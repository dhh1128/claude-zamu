"""Recognize only the constant doorbell in a visible Codex composer."""

from __future__ import annotations

import re

DOORBELL = " >>> session-coord inbox"
ANSI = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\))")
CODEX_BUSY = re.compile(r"^•\s+(?:Working|Waiting for background terminal)\b")


def _working_before(lines: list[str], prompt: int) -> bool:
    """The active status sits just above the bottom composer, sometimes above a tip."""
    for line in reversed(lines[:prompt]):
        if not line or line.startswith(("└", "↳", "Tip:")):
            continue
        return bool(CODEX_BUSY.match(line))
    return False


def composer(capture: str | None) -> str | None:
    """Return exact, empty, other, working, or None when no usable composer is visible."""
    if capture is None:
        return None
    lines = [ANSI.sub("", line).strip() for line in capture.splitlines()]
    for i in range(len(lines) - 1, -1, -1):
        line = lines[i]
        if not line.startswith("›"):
            continue
        if _working_before(lines, i):
            return "working"
        value = line[1:].strip()
        if value == DOORBELL.strip():
            return "exact"
        if not value or value.startswith("Ask Codex to do anything"):
            return "empty"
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
