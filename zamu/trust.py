"""Read Claude Code's per-account, per-directory workspace trust state."""

from __future__ import annotations

import json
import os
from pathlib import Path


def state_path(config_dir: str, *, home: Path | None = None) -> Path:
    """The default account has a special state path outside its config directory."""
    home = home or Path.home()
    directory = Path(config_dir).expanduser() if config_dir else home / ".claude"
    return (home / ".claude.json" if directory == home / ".claude" else
            directory / ".claude.json")


def workspace_trusted(config_dir: str, root: str, *, home: Path | None = None) -> bool | None:
    """Return inherited trust, False when absent, None when state is unfamiliar."""
    try:
        doc = json.loads(state_path(config_dir, home=home).read_text())
    except FileNotFoundError:
        return False
    except (OSError, UnicodeError, json.JSONDecodeError):
        return None
    if not isinstance(doc, dict) or not isinstance(doc.get("projects"), dict):
        return None
    path = os.path.abspath(os.path.expanduser(root))
    ancestors = {path}
    while path != os.path.dirname(path):
        path = os.path.dirname(path)
        ancestors.add(path)

    unfamiliar = False
    for key, entry in doc["projects"].items():
        if not os.path.isabs(key) or os.path.normpath(key) not in ancestors:
            continue
        if not isinstance(entry, dict) or not isinstance(entry.get("hasTrustDialogAccepted"), bool):
            unfamiliar = True
        elif entry["hasTrustDialogAccepted"]:
            return True
    return None if unfamiliar else False
