"""Preserve confined worker discoveries in a plan-owned, monotonic copy."""

from __future__ import annotations

import hashlib
import json
import os
import stat
import tempfile
from pathlib import Path
from typing import Any


class DiscoveryError(RuntimeError):
    pass


def path(plan_dir: Path, iid: str) -> Path:
    return plan_dir.resolve() / "discoveries" / f"{iid}.md"


def _source(worktree: str) -> dict[str, str] | None:
    if not worktree:
        return None
    root = Path(worktree) / ".zamu"
    files: list[Path] = []

    def visit(entry: os.DirEntry[str]) -> None:
        try:
            if entry.is_symlink():
                raise DiscoveryError(f"{entry.path}: discovery source is a symlink")
            if entry.is_file(follow_symlinks=False):
                files.append(Path(entry.path))
            elif entry.is_dir(follow_symlinks=False):
                with os.scandir(entry.path) as listing:
                    for child in sorted(listing, key=lambda item: item.name):
                        visit(child)
        except OSError as e:
            raise DiscoveryError(f"cannot inspect discoveries in {entry.path}: {e}") from None

    try:
        with os.scandir(root) as listing:
            for entry in sorted(listing, key=lambda item: item.name):
                if entry.name.startswith("discoveries"):
                    visit(entry)
    except FileNotFoundError:
        return None
    except OSError as e:
        raise DiscoveryError(f"cannot list discoveries in {root}: {e}") from None
    if not files:
        return None
    found = {}
    for file in files:
        try:
            found[file.relative_to(root).as_posix()] = file.read_text()
        except (OSError, UnicodeError) as e:
            raise DiscoveryError(f"cannot read discoveries in {file}: {e}") from None
    return found


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def _render(files: dict[str, str]) -> str:
    if len(files) == 1:
        return next(iter(files.values()))
    return "\n".join(f"## {name}\n\n{body}" for name, body in sorted(files.items()))


def _merge_body(old: str, new: str) -> str:
    if new.startswith(old):
        return new
    if old.startswith(new) or not new:
        return old
    return old.rstrip("\n") + "\n\n" + new


def _destination(plan_dir: Path, iid: str, worktree: str) -> Path:
    dest = path(plan_dir, iid)
    try:
        if dest.is_symlink():
            raise DiscoveryError(f"{dest}: discoveries destination is a symlink")
        resolved = dest.resolve()
        if worktree:
            tree = Path(worktree).resolve()
            if resolved == tree or tree in resolved.parents:
                raise DiscoveryError(f"{dest}: discoveries destination resolves inside the worker worktree")
            siblings = tree.parent if tree.parent.name == ".worktrees" else None
            if siblings and siblings in resolved.parents:
                raise DiscoveryError(f"{dest}: discoveries destination resolves inside a worker worktree")
        if dest.parent.is_symlink():
            raise DiscoveryError(f"{dest.parent}: discoveries directory is a symlink")
    except OSError as e:
        raise DiscoveryError(f"cannot inspect discoveries destination {dest}: {e}") from None
    return dest


def _snapshot_path(dest: Path, iid: str) -> Path:
    directory = dest.parent / ".sources"
    if directory.is_symlink():
        raise DiscoveryError(f"{directory}: discovery mirror directory is a symlink")
    return directory / f"{iid}.json"


def _snapshot(snapshot: Path) -> dict[str, str] | None:
    if snapshot.is_symlink():
        raise DiscoveryError(f"{snapshot}: discovery snapshot is a symlink")
    try:
        raw = snapshot.read_text()
    except FileNotFoundError:
        return None
    except (OSError, UnicodeError) as e:
        raise DiscoveryError(f"cannot read discovery snapshot {snapshot}: {e}") from None
    try:
        files = json.loads(raw)
    except json.JSONDecodeError as e:
        raise DiscoveryError(f"invalid discovery snapshot {snapshot}: {e}") from None
    if not isinstance(files, dict) or not all(isinstance(k, str) and isinstance(v, str)
                                               for k, v in files.items()):
        raise DiscoveryError(f"invalid discovery snapshot {snapshot}: expected a file map")
    return files


def _write(path: Path, body: str) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=path.name + ".", dir=path.parent)
    except OSError as e:
        raise DiscoveryError(f"cannot prepare discoveries at {path}: {e}") from None
    try:
        with os.fdopen(fd, "w") as output:
            output.write(body)
            output.flush()
            os.fsync(output.fileno())
        os.replace(tmp, path)
    except OSError as e:
        raise DiscoveryError(f"cannot copy discoveries to {path}: {e}") from None
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def copy(plan_dir: Path, iid: str, worktree: str, rec: dict[str, Any]) -> bool:
    """Merge current source files into the durable mirror under the caller's plan lock."""
    dest = _destination(plan_dir, iid, worktree)
    source = _source(worktree)
    if source is None:
        return False
    snap_path = _snapshot_path(dest, iid)
    saved = _snapshot(snap_path)
    if saved is None and rec.get("discoveries_copy_digest"):
        raise DiscoveryError(f"{snap_path} is missing; restore it before reporting discoveries")
    merged = dict(saved or {})
    for name, body in source.items():
        merged[name] = _merge_body(merged[name], body) if name in merged else body
    body = _render(merged)
    try:
        current = dest.read_text() if dest.exists() else None
    except (OSError, UnicodeError) as e:
        raise DiscoveryError(f"cannot read discoveries at {dest}: {e}") from None
    if current is not None and current != body and _digest(current) != rec.get("discoveries_copy_digest"):
        raise DiscoveryError(f"{dest} has independent discoveries; reconcile it with {worktree}/.zamu/discoveries* before reporting")
    if saved != merged:
        _write(snap_path, json.dumps(merged, sort_keys=True, ensure_ascii=False) + "\n")
    if current != body:
        _write(dest, body)
    rec["discoveries_source_digest"] = _digest(json.dumps(source, sort_keys=True))
    rec["discoveries_copy_digest"] = _digest(body)
    return True


def copied(plan_dir: Path, iid: str, worktree: str, rec: dict[str, Any]) -> bool | None:
    """True only when every current source file is held in a durable, identical plan copy."""
    try:
        dest = _destination(plan_dir, iid, worktree)
        source = _source(worktree)
        if source is None:
            return True
        saved = _snapshot(_snapshot_path(dest, iid))
        if saved is None or _digest(json.dumps(source, sort_keys=True)) != rec.get("discoveries_source_digest"):
            return False
        if not stat.S_ISREG(dest.stat().st_mode):
            return False
        return _digest(dest.read_text()) == rec.get("discoveries_copy_digest") == _digest(_render(saved))
    except FileNotFoundError:
        return False
    except (DiscoveryError, OSError, UnicodeError):
        return None
