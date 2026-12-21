"""Dependency drift: which of the tools a long-running session depends on changed under it.

A PM can run for weeks. Meanwhile the skills, CLIs, hooks and CLAUDE.md files it depends on
get new versions. What a change means depends on how the session takes it in, so every
changed path is put in one of three classes:

- `cli`: a command that runs fresh on every call (`zamu`, `pr-merge`, `session-coord`). The
  change is in effect at once and needs nothing.
- `skill:<name>`: a skill's text. Claude Code injects it once, on first invocation, and a
  second invocation in the same session does not reload it (verified on 2.1.333, DESIGN.md).
  The session reads the current SKILL.md at the path given, before its next step that uses it.
- `session`: CLAUDE.md files, hooks and settings, loaded at session start. Only a fresh
  session takes them, so the PM hands off at its next quiet point.

Sources are found by following symlinks from the account's config directory and the CLIs on
PATH to the git checkouts they live in. Nothing is fetched or pulled: what the box runs is
what is checked out. Every reader returns None when it could not look, which callers report
as unreadable, never as a change.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

CLI = "cli"
SESSION = "session"
SKILL = "skill:"

#: The CLIs a PM or worker calls, looked up on PATH. `ZAMU_DEP_CLIS` (comma separated)
#: replaces the list; an empty value watches none.
DEFAULT_CLIS = ("zamu", "pr-merge", "session-coord", "tagged", "budget", "continue-handoff",
                "panel", "tick")

#: Skills a worker's current step uses, by the state it last reported. zamu's own skill holds
#: the worker-side reporting rules, so every worker uses it.
STEP_SKILLS = {"review": ("zamu", "merge-pr", "land")}
ALWAYS_SKILLS = ("zamu",)


@dataclass(frozen=True)
class Entry:
    cls: str       # cli | session | skill:<name>
    path: str      # the real path, symlinks followed


@dataclass
class Source:
    key: str                      # git toplevel, file path, or plugin:<id>
    kind: str                     # git | file | plugin
    label: str
    entries: list[Entry] = field(default_factory=list)
    #: plugin: the installed_plugins.json that names its install, and the marketplace clone
    #: its commits can be read from.
    record: str = ""
    diff_repo: str = ""


def config_dir() -> Path:
    return Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude").expanduser()


def cli_names() -> tuple[str, ...]:
    raw = os.environ.get("ZAMU_DEP_CLIS")
    if raw is None:
        return DEFAULT_CLIS
    return tuple(n.strip() for n in raw.split(",") if n.strip())


def _git(args: list[str], cwd: str) -> str | None:
    try:
        p = subprocess.run(["git", "-C", cwd, *args], capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return p.stdout if p.returncode == 0 else None


def _real(p: Path) -> str:
    return os.path.realpath(p)


def _claude_md_chain(start: Path, seen: set[str]) -> list[str]:
    """A CLAUDE.md and every file it imports with a line starting `@`, recursively."""
    real = _real(start)
    if real in seen:
        return []
    seen.add(real)
    out = [real]
    try:
        text = Path(real).read_text()
    except OSError:
        return out
    for line in text.splitlines():
        m = re.match(r"@(\S+)\s*$", line.strip())
        if m:
            p = Path(m.group(1)).expanduser()
            if not p.is_absolute():
                p = Path(real).parent / p
            out += _claude_md_chain(p, seen)
    return out


def _infer(path: Path) -> str:
    """The class of a path a plan names in `depends_on_tools`."""
    if path.is_dir() and (path / "SKILL.md").is_file():
        return SKILL + path.name
    if path.name == "SKILL.md":
        return SKILL + path.parent.name
    if path.is_file() and os.access(path, os.X_OK):
        return CLI
    return SESSION


def _plugins(cdir: Path) -> list[Source]:
    record = cdir / "plugins" / "installed_plugins.json"
    if not record.exists():
        return []
    try:
        doc = json.loads(record.read_text())
    except (OSError, ValueError):
        doc = None
    try:
        markets = json.loads((cdir / "plugins" / "known_marketplaces.json").read_text())
    except (OSError, ValueError):
        markets = {}
    plugins = doc.get("plugins") if isinstance(doc, dict) else None
    if not isinstance(plugins, dict):
        # A record that exists but cannot be understood is one unreadable source, so the PM
        # hears about it rather than getting a baseline with no plugins in it.
        return [Source(key="plugin:?", kind="plugin", label="installed_plugins.json",
                       record=str(record))]
    if not isinstance(markets, dict):
        markets = {}
    out = []
    for pid in sorted(k for k in plugins if isinstance(k, str)):
        market = markets.get(pid.partition("@")[2])
        loc = market.get("installLocation", "") if isinstance(market, dict) else ""
        loc = loc if isinstance(loc, str) else ""
        out.append(Source(key=f"plugin:{pid}", kind="plugin", label=pid, record=str(record),
                          diff_repo=loc))
    return out


def discover(cdir: Path, clis: tuple[str, ...], which: Callable[[str], "str | None"],
             extra: tuple[str, ...] = ()) -> list[Source]:
    """Every source the account and the plan depend on, grouped by git checkout."""
    entries: list[Entry] = []
    skills = cdir / "skills"
    if skills.is_dir():
        for p in sorted(skills.iterdir()):
            if not p.name.startswith(".") and p.name != "synced" and (p / "SKILL.md").is_file():
                entries.append(Entry(SKILL + p.name, _real(p)))
    hooks = cdir / "hooks"
    if hooks.is_dir():
        for p in sorted(hooks.iterdir()):
            entries.append(Entry(SESSION, _real(p)))
    if (cdir / "settings.json").exists():
        entries.append(Entry(SESSION, _real(cdir / "settings.json")))
    if (cdir / "CLAUDE.md").exists():
        entries += [Entry(SESSION, p) for p in _claude_md_chain(cdir / "CLAUDE.md", set())]
    for name in clis:
        found = which(name)
        if found:
            entries.append(Entry(CLI, _real(Path(found))))
    for raw in extra:
        p = Path(raw).expanduser()
        entries.append(Entry(_infer(p), _real(p)))

    by_key: dict[str, Source] = {}
    tops: dict[str, str | None] = {}
    for e in entries:
        p = Path(e.path)
        d = str(p if p.is_dir() else p.parent)
        if d not in tops:
            top = _git(["rev-parse", "--show-toplevel"], d) if Path(d).is_dir() else None
            tops[d] = top.strip() if top else None
        top = tops[d]
        if top:
            src = by_key.setdefault(top, Source(key=top, kind="git", label=Path(top).name))
        else:
            src = by_key.setdefault(e.path, Source(key=e.path, kind="file", label=p.name))
        if e not in src.entries:
            src.entries.append(e)
    return list(by_key.values()) + _plugins(cdir)


def _hash_path(p: Path) -> str | None:
    h = hashlib.sha256()
    try:
        if p.is_file():
            h.update(p.read_bytes())
            return h.hexdigest()
        if p.is_dir():
            for f in sorted(p.rglob("*")):
                if ".git" in f.relative_to(p).parts or not f.is_file():
                    continue
                h.update(str(f.relative_to(p)).encode() + b"\0" + f.read_bytes() + b"\0")
            return h.hexdigest()
    except OSError:
        return None
    return None


def snapshot(src: Source) -> dict[str, Any] | None:
    """What the source is now, or None when it could not be read."""
    if src.kind == "git":
        head = _git(["rev-parse", "HEAD"], src.key) if Path(src.key).is_dir() else None
        return {"head": head.strip()} if head else None
    if src.kind == "file":
        p = Path(src.key)
        digest = _hash_path(p)
        if digest is None:
            return None
        try:
            mtime = p.stat().st_mtime
        except OSError:
            return None
        return {"hash": digest, "mtime": mtime}
    try:
        installs = json.loads(Path(src.record).read_text())["plugins"][src.label]
        rec = installs[0]
    except (OSError, ValueError, KeyError, IndexError, TypeError):
        return None
    if not isinstance(rec, dict) or not isinstance(rec.get("installPath"), str):
        return None
    if not Path(rec["installPath"]).is_dir():
        return None  # the install it names is gone: could not look, not unchanged
    sha = rec.get("gitCommitSha") or rec.get("version") or ""
    if not isinstance(sha, str):
        return None
    root = Path(rec["installPath"])
    try:
        skills = {}
        skill_root = root / "skills"
        if skill_root.is_dir():
            for directory in skill_root.iterdir():
                text = directory / "SKILL.md"
                if text.is_file():
                    digest = _hash_path(text)
                    if digest is None:
                        return None
                    skills[directory.name] = digest
        session = {}
        for name in ("hooks", "hooks.json", ".claude-plugin"):
            path = root / name
            if path.exists():
                digest = _hash_path(path)
                if digest is None:
                    return None
                session[name] = digest
    except OSError:
        return None
    return {"sha": sha, "path": rec["installPath"], "skills": skills,
            "session": session}


def same(a: dict[str, Any] | None, b: dict[str, Any] | None) -> bool:
    """Whether two snapshots are one version. A file's mtime alone moving is not a change."""
    if a is None or b is None:
        return a is b
    if "hash" in a or "hash" in b:
        return a.get("hash") == b.get("hash")
    return a == b


def notice_id(snap: dict[str, Any] | None) -> str:
    """Content-aware version for a PM notice; omit cache path and file mtime."""
    if snap is None:
        return "unreadable"
    value = {key: snap[key] for key in ("head", "sha", "hash", "skills", "session")
             if key in snap}
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def _classify_repo(src: Source, path: str) -> str | None:
    """The class of a changed path in a git source: the most specific entry containing it.

    A path outside every entry is `cli` when the checkout provides a CLI (its implementation
    usually lives beside the entry point), and is ignored otherwise.
    """
    best, best_len = None, -1
    for e in src.entries:
        sub = os.path.relpath(e.path, src.key)
        sub = "" if sub == "." else sub
        if sub == "" or path == sub or path.startswith(sub + "/"):
            if len(sub) > best_len:
                best, best_len = e.cls, len(sub)
    if best is None and any(e.cls == CLI for e in src.entries):
        return CLI
    return best


def _classify_plugin(path: str) -> str:
    parts = path.split("/")
    if "skills" in parts:
        i = parts.index("skills")
        if i + 1 < len(parts) - 1:
            return SKILL + parts[i + 1]
    if "hooks" in parts or ".claude-plugin" in parts:
        return SESSION
    return CLI


def _plugin_contents(install: str) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {CLI: ["?"]}
    root = Path(install)
    if (root / "skills").is_dir():
        for d in sorted((root / "skills").iterdir()):
            if (d / "SKILL.md").is_file():
                out[SKILL + d.name] = ["?"]
    if (root / "hooks").is_dir() or (root / "hooks.json").is_file():
        out[SESSION] = ["?"]
    return out


def diff(src: Source, old: dict[str, Any] | None,
         new: dict[str, Any]) -> dict[str, Any]:
    """What changed from `old` to `new`: {"classes": {cls: [paths]}, "subjects": [...]}.

    `old` None means a source that was not there before: every class it provides. When the
    commits cannot be compared (history rewritten, a plugin's marketplace clone without them),
    every class the source provides is reported, with `?` for the paths.
    """
    classes: dict[str, list[str]] = {}
    subjects: list[str] = []

    def add(cls: str | None, path: str) -> None:
        if cls is not None and path not in classes.setdefault(cls, []):
            classes[cls].append(path)

    def result() -> dict[str, Any]:
        if src.kind == "plugin" and old is not None:
            if "skills" in old and "skills" in new:
                for name in old["skills"].keys() | new["skills"].keys():
                    if old["skills"].get(name) != new["skills"].get(name):
                        add(SKILL + name, f"skills/{name}/SKILL.md")
                for cls in list(classes):
                    if cls.startswith(SKILL):
                        name = cls[len(SKILL):]
                        if old["skills"].get(name) == new["skills"].get(name):
                            classes.pop(cls)
            if "session" in old and "session" in new:
                if old["session"] == new["session"]:
                    classes.pop(SESSION, None)
                else:
                    for name in old["session"].keys() | new["session"].keys():
                        if old["session"].get(name) != new["session"].get(name):
                            add(SESSION, name)
        return {"classes": classes, "subjects": subjects}

    if src.kind == "file" or old is None:
        if src.kind == "plugin":
            return {"classes": _plugin_contents(new.get("path", "")), "subjects": []}
        for e in src.entries:
            add(e.cls, Path(e.path).name)
        return result()
    if src.kind == "git":
        repo, a, b = src.key, old.get("head", ""), new.get("head", "")
    else:
        repo, a, b = src.diff_repo, old.get("sha", ""), new.get("sha", "")
    scope: list[str] = []
    if src.kind == "plugin" and repo:
        # A marketplace that hosts many plugins keeps each under plugins/<name>; only this
        # plugin's commits are its change.
        sub = Path(repo) / "plugins" / src.label.partition("@")[0]
        if sub.is_dir():
            scope = ["--", str(sub.relative_to(repo))]
    names = _git(["diff", "--name-only", a, b, *scope], repo) if repo and a and b else None
    log = (_git(["log", "--format=%s", f"{a}..{b}", *scope], repo)
           if names is not None else None)
    if names is None:
        if src.kind == "plugin":
            classes = _plugin_contents(new.get("path", ""))
            return result()
        for e in src.entries:
            add(e.cls, "?")
        return result()
    for path in names.splitlines():
        if path:
            add(_classify_repo(src, path) if src.kind == "git" else _classify_plugin(path), path)
    subjects = [s for s in (log or "").splitlines() if s]
    return result()


def skill_path(src: Source, snap: dict[str, Any] | None, name: str) -> str:
    """Where the current text of skill `name` from this source can be read."""
    if src.kind == "plugin":
        return str(Path((snap or {}).get("path", "")) / "skills" / name / "SKILL.md")
    for e in src.entries:
        if e.cls == SKILL + name:
            p = Path(e.path)
            return str(p if p.name == "SKILL.md" else p / "SKILL.md")
    return ""


def skills_in(classes: dict[str, list[str]]) -> list[str]:
    return sorted(c[len(SKILL):] for c in classes if c.startswith(SKILL))


def step_skills(state: str) -> tuple[str, ...]:
    return STEP_SKILLS.get(state, ALWAYS_SKILLS)


def describe(classes: dict[str, list[str]], label: str) -> str:
    """`session: CLAUDE.core.md; skill: merge-pr; cli: devenv` for one source's change."""
    parts = []
    session = sorted({Path(p).name for p in classes.get(SESSION, [])})
    if session:
        parts.append("session: " + ", ".join(session))
    skills = skills_in(classes)
    if skills:
        parts.append("skill: " + ", ".join(skills))
    if CLI in classes:
        parts.append(f"cli: {label}")
    return "; ".join(parts)


def merge_describe(changes: dict[str, dict[str, Any]]) -> str:
    """All recorded changes at once, grouped by class, for the board line."""
    session: set[str] = set()
    skills: set[str] = set()
    clis: set[str] = set()
    for ch in changes.values():
        cls = ch.get("classes", {})
        session.update(Path(p).name for p in cls.get(SESSION, []))
        skills.update(skills_in(cls))
        if CLI in cls:
            clis.add(ch.get("label", "?"))
    parts = []
    if session:
        parts.append("session: " + ", ".join(sorted(session)))
    if skills:
        parts.append("skill: " + ", ".join(sorted(skills)))
    if clis:
        parts.append("cli: " + ", ".join(sorted(clis)))
    return "; ".join(parts)


def default_which(name: str) -> str | None:
    return shutil.which(name)
