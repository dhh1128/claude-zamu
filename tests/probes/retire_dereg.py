"""Run with python3 tests/probes/retire_dereg.py from this checkout.

Uses a private tmux server and isolated session-coord state. It never starts a real Claude or
Codex session and always tears down the server it created.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

label = "zamu-probe-retire-dereg"
root = Path(__file__).resolve().parents[2] / ".ignored/tmp/retire-dereg-probe"
repo = root / "repo"
plan = root / "plan"
script = root / "fake-session"


def run(*argv: str, env: dict[str, str] | None = None) -> str:
    result = subprocess.run(argv, capture_output=True, text=True, env=env, timeout=30)
    if result.returncode:
        raise RuntimeError(f"{argv!r}: {result.returncode}: {result.stdout} {result.stderr}")
    return result.stdout


def tmux(*argv: str) -> str:
    return run("tmux", "-L", label, *argv)


if subprocess.run(["tmux", "-L", label, "list-sessions"], capture_output=True).returncode == 0:
    raise SystemExit(f"private tmux server {label} already exists; refusing to use it")

created = False
old_tmux = os.environ.get("TMUX")
try:
    root.mkdir(parents=True, exist_ok=True)
    repo.mkdir(exist_ok=True)
    plan.mkdir(exist_ok=True)
    run("git", "-C", str(repo), "init", "-q")
    (plan / "plan.toml").write_text(f'[items.a]\ntitle="A"\nkind="build"\nrepo="{repo}"\noracle="manual"\n')
    script.write_text("#!/usr/bin/env bash\nbash -c 'exec -a \"$1\" sleep 180' _ \"$2\" &\nwait\n")
    script.chmod(0o755)
    tmux("new-session", "-d", "-s", "probe", "-n", "pm", "-c", str(repo), str(script), "fake-pm", "claude")
    created = True
    for name in ("w1", "w2"):
        tmux("new-window", "-t", "probe:", "-n", name, "-c", str(repo), str(script), f"fake-{name}", "codex")
    socket = tmux("display-message", "-p", "#{socket_path}").strip()
    server = tmux("display-message", "-p", "#{pid}").strip()
    private_env = {**os.environ, "TMUX": f"{socket},{server},0",
                   "CLAUDE_COORD_HOME": str(root / "coord-state")}
    coord_bin = shutil.which("session-coord")
    if not coord_bin:
        raise RuntimeError("session-coord is not on PATH")
    sys.path.insert(0, str(Path(coord_bin).resolve().parents[1]))
    from sessioncoord import tmuxio
    os.environ["TMUX"] = private_env["TMUX"]
    panes = None
    for _ in range(20):
        panes = tmuxio.panes()
        if panes and len(panes) == 3 and all(isinstance(x["claude_pid"], int) for x in panes.values()):
            break
        time.sleep(0.1)
    if panes is None or len(panes) != 3:
        raise RuntimeError(f"private pane discovery failed: {panes!r}")
    names = dict(line.split("\t", 1)[::-1] for line in
                 tmux("list-panes", "-a", "-F", "#{pane_id}\t#{window_name}").splitlines())
    if set(names) != {"pm", "w1", "w2"}:
        raise RuntimeError(f"unexpected private windows: {names!r}")
    for name, pane in names.items():
        pid = panes[pane]["claude_pid"]
        run("session-coord", "register", "--repo", str(repo), "--cwd", str(repo),
            "--session", f"fake-{name}", "--name", name, "--pane", pane,
            "--pid", str(pid), "--engine", "claude" if name == "pm" else "codex",
            env=private_env)
    before = json.loads(run("session-coord", "board", "--repo", str(repo), "--json", env=private_env))
    print("before retire:", sorted(row["session_id"] for row in before))
    assert {row["session_id"] for row in before} == {"fake-pm", "fake-w1", "fake-w2"}
    pane_w1 = names["w1"]
    run("zamu", "worker", "--plan", str(plan), "add", "w1", "--engine", "codex",
        "--session", "fake-w1", "--pane", pane_w1, "--worktree", str(repo), env=private_env)
    print("retire:", run("zamu", "worker", "--plan", str(plan), "retire", "w1", "--keep-worktree", env=private_env).strip())
    after = json.loads(run("session-coord", "board", "--repo", str(repo), "--json", env=private_env))
    print("after retire:", sorted(row["session_id"] for row in after))
    assert {row["session_id"] for row in after} == {"fake-pm", "fake-w2"}
finally:
    if created:
        subprocess.run(["tmux", "-L", label, "kill-server"], capture_output=True, timeout=10)
    if old_tmux is None:
        os.environ.pop("TMUX", None)
    else:
        os.environ["TMUX"] = old_tmux
    shutil.rmtree(root, ignore_errors=True)
