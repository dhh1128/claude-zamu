"""Recognize only the constant doorbell in a visible Codex composer."""

from __future__ import annotations

import re

from . import pane

DOORBELL = " >>> session-coord inbox"
ANSI = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\))")
CODEX_BUSY = re.compile(r"^•\s+(?:Working|Waiting for background terminal)\b")
CODEX_OUTPUT = re.compile(r"^•\s+(?:Ran|Exited|Worked for)\b")
SPINNER = re.compile(r"[\u2800-\u28ff◐◑◒◓⟳]")


def _status_before(lines: list[str], prompt: int) -> tuple[bool, str]:
    """Return whether the visible tail may still be working and its decisive line."""
    last_output = ""
    parents = []
    parent = ""
    for raw in lines[:prompt]:
        if raw.strip() and not raw.startswith(("  ", "\t")):
            parent = raw.strip()
        parents.append(parent)
    for index in range(prompt - 1, -1, -1):
        raw = lines[index]
        line = raw.strip()
        if not line:
            continue
        if last_output and raw.startswith(("  ", "\t")):
            continue  # detail from an older completed tool block is not live status
        if CODEX_BUSY.match(line) or SPINNER.search(line) or "esc to interrupt" in line:
            return True, line
        if line.startswith(("└", "↳", "Tip:")):
            continue
        if line.startswith("Worked for ") or line.startswith("• Worked for "):
            return False, line
        if CODEX_OUTPUT.match(line):
            last_output = line
            continue  # a Working status may still be visible above a completed tool line
        if line.startswith((">_ OpenAI Codex", "~/")):
            return False, last_output or line  # startup chrome, before any work has appeared
        if raw.startswith(("  ", "\t")):
            if CODEX_OUTPUT.match(parents[index]) or parents[index].startswith(
                    ("Worked for ", ">_ OpenAI Codex", "~/")):
                continue  # detail of completed output or startup chrome
            return True, line  # unknown indented status without a completed parent
        if last_output:
            continue  # older prose before the last completed tool block
        return True, line
    return False, last_output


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
        line = ANSI.sub("", pane._drop_prompt_faint(raw)).strip(" │┃║╭╮╰╯─")
        value = line[1:].strip()
        if value == DOORBELL.strip():
            return "exact"
        if not value:
            return "empty"
        return "other"
    return None
