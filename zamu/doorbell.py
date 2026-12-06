"""Recognize only the constant doorbell in a visible Codex composer."""

from __future__ import annotations

import re

DOORBELL = " >>> session-coord inbox"
ANSI = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\))")


def composer(capture: str | None) -> str | None:
    """Return exact, empty, other, or None when no usable composer is visible."""
    if capture is None:
        return None
    lines = [ANSI.sub("", line).strip() for line in capture.splitlines()]
    for line in reversed(lines):
        if not line.startswith("›"):
            continue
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
