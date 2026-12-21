"""Extract a worker's last words from one visible tmux pane capture."""

from __future__ import annotations

import re

ANSI = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\))")
BOX = "│┃║╭╮╰╯┌┐┘─━═╶╴╺╸┬┴┼"
CLAUDE_STATUS = re.compile(r"^✻\s+\S+\s+for\s+\S+")
CODEX_FOOTER = re.compile(r"^[\w.-]+(?:\s+[\w.-]+)?\s+·\s+(?:~|/)[^·]+\s+·")
CODEX_WORKING = re.compile(r"^•\s+Working\s+\([^)]*\)")
CODEX_DONE = re.compile(r"^Worked for \d.*\s+•\s+\d{1,2}:\d{2}$")
CONTEXT_LEFT = re.compile(r"^\d+% context left$")
SHELL_COUNT = re.compile(r"(?:^|·)\s*[1-9]\d*\s+shells?(?:\s+still running)?\s*(?:·|$)")
INPUT_PREVIEW = 60
MAX_QUOTE = 80
UNSENT_PREFIX = '(unsent input: "'
UNSENT_SUFFIX = '")'


def trust_dialog(capture: str) -> bool:
    """Recognize Claude Code's visible workspace trust choice, not prose about trust."""
    lines = (ANSI.sub("", raw).strip().strip(BOX + " ").removeprefix("❯").strip()
             for raw in capture.splitlines())
    visible = " ".join(" ".join(lines).split()).casefold()
    return "yes, i trust this folder" in visible and "enter to confirm" in visible


def _chrome(line: str) -> bool:
    return (not line or line.startswith(("❯", "›", "⏵", "? for shortcuts",
                                         "shift+tab to cycle", "Tip:", "+ Show details",
                                         "• Ran ", "• Messages to be submitted", "↳", "└",
                                         "+ ")) or
            bool(CLAUDE_STATUS.match(line) or CODEX_FOOTER.match(line) or
                 CODEX_WORKING.match(line) or CODEX_DONE.match(line) or
                 CONTEXT_LEFT.match(line)))


def _preview_input(parts: list[str]) -> str | None:
    text = " ".join(" ".join(parts).split())
    if not text or text.startswith(("Ask Codex to do anything", "Ask Claude", "Try ")):
        return None
    escaped = text.replace('"', r'\"')
    content_limit = min(INPUT_PREVIEW + 1, MAX_QUOTE - len(UNSENT_PREFIX + UNSENT_SUFFIX))
    if len(escaped) > content_limit:
        hard = escaped[:content_limit - 1]
        at_word = hard.rsplit(" ", 1)[0]
        cut = hard if len(hard) - len(at_word) > len(hard) // 3 else at_word
        escaped = cut.rstrip("\\ ") + "…"
    return UNSENT_PREFIX + escaped + UNSENT_SUFFIX


def last_visible_line(capture: str) -> str | None:
    """Skip Claude and Codex borders, prompts, and status chrome."""
    raw_lines = []
    prompt = False
    for raw in capture.splitlines():
        bare = ANSI.sub("", raw)
        line = bare.strip().strip(BOX + " ").strip()
        if line.startswith(("❯", "›")):
            prompt = True
        elif prompt and not bare.startswith(("  ", "\t")) and line:
            prompt = False
        if prompt:
            raw = _drop_prompt_faint(raw) if line.startswith(("❯", "›")) else _drop_faint(raw)
        raw_lines.append(ANSI.sub("", raw))
    lines = [raw.strip().strip(BOX + " ").strip() for raw in raw_lines]
    indented = [raw.startswith(("  ", "\t")) for raw in raw_lines]

    # Submitted prompts, tool calls, and queued messages can all wrap onto indented lines.
    block = ""
    skip: set[int] = set()
    prompt_continuations: set[int] = set()
    for i, line in enumerate(lines):
        if line.startswith(("• Messages to be submitted", "└")):
            block = "other"
            skip.add(i)
        elif line.startswith("• Ran "):
            block = "run"
            skip.add(i)
        elif line.startswith(("❯", "›")):
            block = "prompt"
            skip.add(i)
        elif block and (not line or indented[i] or line.startswith(("↳", "+"))):
            if block == "prompt" and indented[i] and line and not _chrome(line):
                prompt_continuations.add(i)
            skip.add(i)
        else:
            block = ""

    # A bottom input box can wrap over several indented lines. An output line below a historical
    # prompt is not part of that box, so reject a candidate as soon as such a line appears.
    for i in range(len(lines) - 1, -1, -1):
        if not lines[i].startswith(("❯", "›")):
            continue
        parts = [lines[i][1:].strip()]
        for j in range(i + 1, len(lines)):
            if lines[j].startswith(("• Ran ", "• Working ")):
                break
            if _chrome(lines[j]) or (j in skip and j not in prompt_continuations):
                continue
            if not indented[j] or lines[j].startswith(("•", "↳", "└", "+")):
                break
            parts.append(lines[j])
        else:
            return _preview_input(parts) or _last_worker_line(lines[:i], skip)

    return _last_worker_line(lines, skip)


def background_shells_running(capture: str) -> bool:
    """Read Claude Code's current footer, not an old completion line above it."""
    footer = ""
    for raw in capture.splitlines():
        line = ANSI.sub("", raw).strip()
        if line.startswith("⏵⏵"):
            footer = line
    return bool(SHELL_COUNT.search(footer))


def _last_worker_line(lines: list[str], skip: set[int]) -> str | None:
    for i in range(len(lines) - 1, -1, -1):
        line = lines[i]
        if i not in skip and not _chrome(line):
            return " ".join(line.removeprefix("• ").split())
    return None


SGR = re.compile(r"\x1b\[([0-9;:]*)m")


def _faint_after(params: str, faint: bool) -> bool:
    """Whether text after this SGR sequence is faint, reading its parameters in order.

    Only a standalone 2 sets faint. A 2 inside an extended colour (38;5;2, 38;2;R;G;B, and
    the same after 48 or 58) is a colour argument, and 0, 22 or an empty sequence reset.
    """
    # Colon components belong to one SGR parameter (for example 4:2 is double underline).
    # Only semicolons separate attributes that can turn faint on or off.
    ps = params.split(";") if params else [""]
    i = 0
    while i < len(ps):
        p = ps[i]
        if p in ("", "0", "22"):
            faint = False
        elif p == "2":
            faint = True
        elif p in ("38", "48", "58"):
            i += {"5": 2, "2": 4}.get(ps[i + 1] if i + 1 < len(ps) else "", 0)
        i += 1
    return faint


def _drop_faint(raw: str, faint: bool = False) -> str:
    out, pos = [], 0
    for m in SGR.finditer(raw):
        if not faint:
            out.append(raw[pos:m.start()])
        out.append(m.group(0))
        faint = _faint_after(m.group(1), faint)
        pos = m.end()
    if not faint:
        out.append(raw[pos:])
    return "".join(out)


def _drop_prompt_faint(raw: str) -> str:
    """Keep the prompt glyph even when its own styling includes SGR 2."""
    at = min(i for i in (raw.find("❯"), raw.find("›")) if i >= 0)
    end = at + 1
    while end < len(raw) and raw[end] in (" ", "\xa0"):
        end += 1
    prefix = raw[:end]
    faint = False
    for m in SGR.finditer(prefix):
        faint = _faint_after(m.group(1), faint)
    return prefix + _drop_faint(raw[end:], faint)


TAIL_LINES = 15


def tail(capture: str, n: int = TAIL_LINES) -> list[str]:
    """The last `n` non-blank lines of an escape-preserving capture, ANSI stripped.

    On a prompt line (`❯` or `›`), dim text is Claude Code's automatic suggestion, not anything
    the worker said or anyone typed, so it is cut before the escapes are stripped; a prompt left
    empty by that is chrome and dropped. Lines made only of box-drawing characters are dropped
    too. Everything else on the screen is kept as it reads, because the PM is deciding what the
    worker is asking and should see it, not zamu's guess at it.
    """
    out = []
    for raw in capture.splitlines():
        bare = ANSI.sub("", raw).strip().strip(BOX + " ")
        if bare.startswith(("❯", "›")):
            raw = _drop_prompt_faint(raw)
            if not ANSI.sub("", raw).strip().strip(BOX + " ")[1:].strip():
                continue
        line = ANSI.sub("", raw).rstrip()
        if line.strip().strip(BOX + " "):
            out.append(line)
    return out[-n:] if n else []
