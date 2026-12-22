# zamu

*Swahili: a turn of duty; a watch. Called `foreman` until 2026-10-12; the `foreman` command still works for one release.*

A Claude Code plugin that acts as the project manager for a plan of work spread across several repositories. It holds the dependency graph on disk, launches a worker Claude session for each item whose dependencies are done, watches the workers without reading their context, checks each item's exit condition itself, and routes every decision to you through one queue. It never does the work: it does not edit code, merge, or post anywhere.

It is a sibling of [session-coord](https://github.com/dhh1128/claude-session-coord), which keeps sessions in one project from tangling, and depends on it for liveness, the ask queue and messaging.

## What problem it solves

When a change has to land in one repo before the next can take it, and another waits on an upstream release, and a third needs a decision only you can make, somebody has to hold that graph. Without a tool that somebody is you: you notice the release, open the next window, paste the next brief, and remember who is waiting on what. zamu holds it instead.

## Install

```
/plugin marketplace add dhh1128/claude-zamu
/plugin install zamu@zamu
```

Install session-coord the same way. Requirements: Python 3.11 or later, git, tmux, and `gh` for pull-request oracles.

## A plan

```
zamu init roadmap                     # ~/.local/state/zamu/plans/roadmap/plan.toml
zamu init roadmap --dir ~/private/plans/roadmap   # kept in a private repo, linked by name
```

`init` also writes `pm.md` beside `plan.toml`. Fill in that standing PM brief with the plan's context, peers and rules so a replacement session can take over from disk.

```toml
[plan]
due = 2026-11-17
common_brief = "briefs/common.md"

[items.lib-release]
title = "lib 0.10.0 released"
kind = "external"                 # waits on the world; zamu only polls
oracle = "cmd:pip index versions lib | grep -q 0.10.0"

[items.app-bump]
title = "Bump lib in app"
kind = "build"                    # a worker session does it
repo = "/home/me/code/app"
depends_on = ["lib-release"]
oracle = "pr:me/app#42"           # done when merged; zamu checks, not the worker
brief = "briefs/app-bump.md"
estimate = "2d"

[items.posture]
title = "Release posture"
kind = "decision"                 # you decide; zamu files one ask and never launches
question = "Ship the app bump in 1.4 or hold it for 2.0?"
```

A plan may also declare pins its evidence rests on, and the documents the PM itself maintains:

```toml
[plan]
freeze = 2026-10-16
owns = ["/home/me/code/app/docs/status.md"]

[pins.core]
cmd = "git -C /home/me/code/app show HEAD:pyproject.toml | grep -o 'core.git@[0-9a-f]*'"

[items.release-check]
rests_on = ["core"]               # a moved pin makes this item's evidence stale
engine = "codex"                  # launched with config's [engines] codex command
# engine = ["codex", "claude"]     # try in order; a single string keeps its old meaning
tier = "standard"                 # deep, standard, or light; mapped by box config per engine
# model = "gpt-5.3-codex"         # optional exact model, overriding the tier mapping
```

Items can also say who they wait on and when to nag, and a decision can be held until a wait drags on:

```toml
[items.upstream-merges]
kind = "external"
waiting_on = "Sam Smith"          # "user" means you; zamu then files you an ask to do it
nag_after = "14d"

[items.fork-fallback]
kind = "decision"
ask_when = "upstream-merges waits > 21d"   # or a date
```

zamu also watches pull requests for change: every PR URL a worker puts in a report, every `pr:` oracle, and any listed in `watch_prs`, on an item (a PR it waits on in another repo) or under `[plan]` (watched until it merges or closes):

```toml
[plan]
watch_prs = ["org/upstream#5"]

[items.app-bump]
watch_prs = ["https://github.com/org/lib/pull/88"]
```

A review or comment from anyone but zamu's own gh account and bots, CI turning red (or green again), the head moving to someone else's commit, a merge, a close, a draft toggle, a conflict with the base, and a week without activity are each reported once to the PM through the watcher. Those a worker should act on (reviews, comments, red CI, a conflict, a close, someone else's push) also stay on the board until the item's worker reports again or the PM runs `zamu prs --ack`, and go to the worker through `zamu tell` when it is live; a tell that fails is tried again next pass. On a plan with `autolaunch = true`, a parked worker owed such news is resumed and a dead one relaunched into its conversation, once per piece of news, through the same slot, admission and budget checks as any launch. The watcher reads them once a day by default (`pr_watch_minutes`) with one GraphQL query per repo. A PR that cannot be read is read again half an hour later, and reported once as unreadable if that fails too.

Set `merged_by = "external"` under `[plan]` or on an item when a maintainer outside the plan lands its PR. Its worker's `review` report wakes the PM with the PR URL and parks the worker immediately, preserving its conversation and worktree while freeing its slot. PR news can resume it under `autolaunch`. For an existing plan without the key, `zamu worker park <wid>` parks a worker with a review item and any other items waiting or stuck; it refuses unblocked running work. External PRs do not enter the plan's merges queue.

A PM can run for weeks, so zamu notices when the tools it depends on change under it. It follows the symlinks in the account's `skills/` and `hooks/`, the `@` imports of its `CLAUDE.md`, its `settings.json`, its installed plugins and the CLIs on PATH (`zamu`, `pr-merge`, `session-coord`, `tagged`, `budget`, `continue-handoff`, `panel`, `tick`; `ZAMU_DEP_CLIS` replaces the list) to the checkouts behind them. A plan adds paths of its own:

```toml
[plan]
depends_on_tools = ["~/code/me/prompts/chat-voice/chat-voice.md"]
# Give these before the first PM start when its account differs from the caller's.
claude_config_dir = "~/.claude-tessera"
pm_repo = "/home/me/code/tessera/docs"
```

`zamu attach` records the PM's effective `CLAUDE_CONFIG_DIR` for later watcher passes. A plan's `claude_config_dir` selects the account before the first attachment and for a fresh PM launch; the attached PM's actual account governs drift checks while it runs. `pm_repo` chooses the working directory for the first `pm start`; later starts reuse the attached PM's repo. A worker uses its item's `claude_config_dir` when set, then a `.claude-account` marker in its worktree ancestry. With `claude-acct`, it next uses a simple `CLAUDE_CONFIG_DIR` export in an ancestor `.envrc`, then the default account (`~/.claude-personal` when present, otherwise `~/.claude`). With a direct `claude` command, it inherits the PM account because that launcher has no directory account rule. The selected account is saved at launch for later tool checks. The default `~/.claude` account is launched with `CLAUDE_CONFIG_DIR` unset.

Before a Claude worker or PM starts, zamu checks that account's Claude Code state for trust of the worktree or repo path, including its ancestors. With a direct `claude` command and no saved account, the current `CLAUDE_CONFIG_DIR` supplies that account. If neither the workspace nor an ancestor is trusted, or the state cannot be read, zamu stops the dry run and launch before any worktree or window is created. The error gives a command to open Claude in that directory under the selected account, accept its trust choice, and retry; zamu does not edit Claude's state.

`attach` and `pm start|restart --go` record each source's HEAD commit, or a content hash for a file outside git. On the oracle cadence the watcher compares the local checkouts (it never fetches) and reports each new version once, classified per changed path: `cli` needs nothing, `skill:<name>` means read the current SKILL.md it names (re-invoking a skill does not reload it), and `session` (CLAUDE.md, hooks, settings) means a `continue-handoff` at the next quiet point. Account skill discovery requires a visible directory with `SKILL.md`, and plugin skill and hook notices require changed installed content. A change only to CLIs is logged without waking the PM. The board shows `tools: 2 changed since PM start (session: CLAUDE.core.md; skill: merge-pr)` until `zamu pm rebaseline <plan>`. A live worker is told once when a skill its current step uses changed: zamu's own always, merge-pr and land while it is in review.

Oracles are `pr:owner/repo#N` (merged), `cmd:<shell>` (exits 0), `file:<path>` (exists), or `manual` (closed with `zamu mark`). A list means all must hold. Cycles, dangling dependencies and malformed oracles are refused when the plan loads.

## Commands

```
zamu board                  the compact status a waking PM reads
zamu portfolio [--json]     one compact board across every plan on this box
zamu feedback --plan <p> "<text>"   record a field observation
zamu feedback --list [--since YYYY-MM-DD]   list observations
zamu priority [<plan> <n> | --reserve <plan> <slots>]  show or set box scheduling order
zamu dashboard [--all]      Daniel's on-demand status for this plan, or every plan
zamu pulse                  check oracles and workers, escalate decisions, print the board
zamu launch --ready         what would launch now; prints the exact commands, runs nothing
zamu launch --ready --go    create worktrees, open tmux windows, start workers
zamu launch --relaunch <id> --go   resume a dead worker's conversation
zamu resume <id>              resume a parked worker when its named asks close
zamu admit                  ask the plan's admit hook now: 0 admits, 75 holds, 2 could not look
zamu resume <id> --unblocked "why"   PM clears a wait with no named ask
zamu adopt <id> --session <sid>   take on a worker started by hand
zamu worker add <wid> --engine codex|subagent|claude [--pane] [--session]
zamu worker list              show registered workers and their last checked status
zamu worker repoint <wid> --worktree <new-path>   recover a live worker after its repo moves
zamu worker retire <wid> [--keep-worktree]   close a proven window; keep the branch; active named-ask waits require --keep-worktree
zamu assign <id> <wid>      give an item to a registered worker; prints its brief
zamu tell [--plan <p>] <item|wid> "<text>"   file mail for its recorded worker and ring its pane
zamu verify <id> [--ok EVIDENCE | --fail WHY]   after a pin moved
zamu rules [--add TEXT --source ASK]   the plan's standing rules
zamu report <id> <running|review|done|stuck|waiting> "<line>" [--on <target>] [--claim-pid <pid>]   for workers
zamu mark <id> <done|abandoned|reset> --note "<why>"
zamu attach --target <pm>   let worker reports wake the PM session
zamu pm start <plan> --tmux-session <session>       preview a fresh PM window
zamu pm start <plan> --tmux-session <session> --go  start it
zamu pm restart <plan>       preview replacement of a dead PM
zamu pm restart <plan> --go  start the replacement
zamu pm rebaseline <plan>    take the current tool versions as what the PM runs on
zamu reap [--go]            list leftover processes; kill those no live worker owns
zamu watch [--plan] [--exit-on-news]   pulse, autolaunch, wake PMs only with news
zamu service install|status|uninstall  run the watcher as a systemd user service
zamu budget codex|openrouter|claude    standalone account budget probes
zamu prs [--check] [--ack <pr|item|all>]   watched PRs, a read now, or a handled change off the board
zamu show <id>              one item in full
zamu check | plans | addendum
```

Use `zamu tell <item|wid> - < message.txt` to read a message from stdin. This keeps the message body out of the command arguments.

PM commands use the tmux session and repo recorded by `attach`; `--tmux-session` overrides the session and is required when the plan has no prior attachment. On a plan's first start, run the command from the repo the PM should use. Both commands default to a dry run. The watcher files an `A` ask to restart a PM when its session has disappeared and the plan has active workers or attention; it never starts one automatically.

## Where it keeps things

`~/.local/state/zamu/plans/<name>/`: `plan.toml` and `pm.md` (yours), `state.json` and `events.jsonl` (zamu's). Override the root with `ZAMU_HOME`. Workers' worktrees are `<repo>/.worktrees/<topic>`.

A worker confined to its worktree can append a newline terminated report to `<worktree>/.zamu/reports`: `<ISO time> <running|review|done|stuck|waiting> <one line>`. Each pulse reads complete new lines from active workers and handles them like `zamu report`. zamu creates `.zamu/.gitignore` when it launches a worktree.

If a repository moves while its worker is live, update that item's `repo` path in the plan, have the worker register its session with session-coord from the moved worktree, then run `zamu worker repoint <wid> --worktree <new-repo>/.worktrees/<topic>`. The command checks the registration, pane, process and linked branch, repairs Git's worktree pointers, and updates the saved worker and item paths. It refuses when the old worktree still exists or the evidence disagrees.

A `waiting` report without `--on` is a wait on Daniel, except when its line names A/Q IDs and at least one is open in the item's ask queues; the open IDs become named ask targets, and already closed IDs are called out. `--on` names a file path, one or more `A-` or `Q-` ask IDs in the item's repository, or `pm` for a worker queued by its PM. Use `--on file:READY` for a missing extensionless file, or `--on ask:Q-ABCD,Q-EFGH` to name asks explicitly; bare paths and ask IDs remain accepted when their kind is clear. Pulse records a file's modification time and size at report time and calls attention when they change; it likewise calls attention once when any observed open ask closes. A target change stays on the board until the worker reports progress. Session names are not accepted because session-coord does not expose message history to zamu. File reports can infer named open asks from the line; use the command for explicit file and PM targets.

If you intentionally start a detached process, add `--claim-pid <pid>` to a report while it is running. Repeat the option to claim several processes. zamu records each process's pid and start time, including descendants seen by later scans, and excludes them from leftover checks while your worker is live; it reports survivors after your worker is retired or gone. Exited process identities are removed from the claim. A claim needs a readable process table, so use the command rather than a file report.

## Configure

`~/.config/zamu/config.toml`, every key optional:

```toml
max_workers = 3            # ZAMU_MAX_WORKERS overrides; a plan can only lower it
park_after_minutes = 30   # idle workers give back their windows and slots
stall_hours = 4
launch_grace_minutes = 3
tmux_session = ""          # default: the session zamu is run from
claude = ["claude"]        # the command that starts a worker, with any flags it needs
escalate = "session-coord" # or "none"
pr_watch_minutes = 1440    # how often watched PRs are read (daily)
pr_stale_days = 7          # an open watched PR this quiet is said to be stale, once
pr_tell_workers = true     # tell a live worker when its PR needs it to act

[priority]
roadmap = 5              # higher goes first; unlisted plans default to 0

[reserve]
roadmap = 1              # desired minimum slots while it has ready work
```

Workers are started by tmux, not by your interactive shell, so a shell function or alias that adds flags to `claude` does not apply to them. Put the flags in `claude` (or under `[engines]`). Choose them knowingly: a worker runs unattended, so a permission prompt stalls it where nobody sees, while a flag that skips permissions or a sandbox lets it act unreviewed. zamu defaults to neither.

A worker that has been waiting is news to its PM well before `nag_after`. Each plan sets `wait_rounds_minutes` under `[plan]` (default 30; 0 turns it off). When a worker has reported `waiting` or `stuck`, or its pane has been quiet over an idle process tree, for that long, the watcher wakes the PM with a round: one line per such worker, giving the item, its state, how long it has waited, the line it is waiting on and its last report, followed by the last 15 non-blank lines of its pane (dim suggestion text at the prompt is left out). A parked worker's tail is captured when it is parked and shown the same way. The same wait comes round again only after a doubling backoff, capped at the item's `nag_after` (14 days without one), and a new report starts a new wait. A worker its PM queued to land (`--on pm`) or waiting on open tagged asks has no rounds. `zamu board` and `zamu dashboard` list waiting workers oldest first with their wait age, and the portfolio's friction line counts worker wait hours, from the first wait until the next `running`, `review` or `done` report, across any park and resume.

A worker that reports `waiting` or `stuck`, or whose pane and process tree stay idle, is parked after `park_after_minutes`. Its window closes, but its session, worktree, dirty file list, last report and ask IDs remain in state. Parked items use no slot. Under autolaunch, the watcher resumes a parked worker when named asks it saw open at parking have all left the queue; for an unlabelled or unfiled wait, the PM can run `zamu resume <id> --unblocked "what changed"`. Resume uses the worker's saved conversation and the usual slot, admission and engine budget checks.

The all-plan watcher pulses every plan before allocating free slots. It serves plans below their reserves first, then higher priorities, breaking ties by the oldest ready item. Priority never stops a running worker. Use `zamu priority` to inspect the order, `zamu priority <plan> <n>` to set a priority, or `zamu priority --reserve <plan> <slots>` to set a reserve. Changes are logged with the actor in `~/.config/zamu/priority.jsonl`.

Engine budgets can be measured with optional commands in `~/.config/zamu/config.toml`:

```toml
budget_refresh_minutes = 10
budget_ask_minutes = 60

[engines]
codex = ["codex"]

[models.claude]
deep = "fable"
standard = "opus"
light = "sonnet"

[models.codex]
deep = { model = "gpt-5.3-codex", reasoning_effort = "high" }
standard = { model = "gpt-5.3-codex", reasoning_effort = "medium" }
light = { model = "gpt-5.3-codex", reasoning_effort = "low" }

[budgets.codex]
probe = ["zamu", "budget", "codex", "--max-pct", "60"]

[budgets.claude]
probe = ["budget", "admit", "--json", "--all"]
```

An item with no `tier` or `model` uses its engine's default model. A tier requires a mapping for the engine chosen at launch; a missing mapping stops that launch with a configuration error. An explicit `model` on the item takes precedence over its tier and uses the engine's default reasoning effort. `zamu launch` shows the tier and resolved model in its dry run, and `zamu show` shows the planned or launched model. Claude receives `--model`; Codex receives `-m` and, when configured, `-c model_reasoning_effort=...`. Budgets remain keyed to the engine account, and the chosen model is saved on the launch record.

A probe prints one JSON object with optional `figure`, `used_pct`, `resets_at`, and `estimate` fields. Exit 0 admits, 75 means not now, and any other exit means zamu could not look. A missing budget entry always admits that engine through this check. An unknown reading can be used only if no preferred engine admits; the board shows it as unknown. CPU and memory admission still falls back to the count cap when its check cannot look. The difference is deliberate: a budget failure can consume a whole worker session, while a box check failure is bounded by the worker count.

A plan can carry rules of its own about when it may start work, which the box's config cannot express without stopping every plan on the box: no new work during its owner's working hours, none while a usage window projects past its limit, none while it has too many open pull requests or while CI minutes or a login have run out. These go in a command the plan names, its admit hook:

```toml
[plan]
admit = ["~/bin/backlog-admit", "--max-open-prs", "10"]   # an argv, run without a shell
admit_timeout_seconds = 30                                 # optional; the default
```

`~` and `$ZAMU_PLAN_DIR` are expanded in the argv; it runs in the plan's directory with `ZAMU_PLAN_DIR` and `ZAMU_PLAN` in its environment. Exit 0 admits, 75 means not now, and anything else, a timeout, or output that is not one JSON object means zamu could not look. Stdout is optional JSON, `{"reason": "work hours until 18:00 MST", "until": "2026-12-01T18:00:00-07:00"}`: `reason` is shown to people, and `until`, a time with a zone, lets zamu skip asking again before then. Could not look holds the launch, unlike box admission, which falls back to the count cap: the hook exists to prevent spend, so an answer nobody could read must not spend. The hook is asked before every start or restart of a worker in the plan (`launch --go`, `--relaunch`, `resume`, and the watcher's autolaunch, resume and restart for a PR), at most once per command or watcher tick, and never stops or parks a live worker. A dry run asks it and says what it heard beside each launch, but still prints the commands. `zamu launch --go --admit-override "<why>"` (or `zamu resume … --admit-override`) skips it for a launch a person directs, and logs the reason and who gave it in `events.jsonl`. `zamu admit [--plan P]` asks it now, ignoring `until`, and prints the verdict, the reason and how long it took; its exit status is 0, 75, or 2 for could not look. The board and the portfolio show `admit: held (<reason>)`, the watcher tells the PM once when a hold begins and once when it ends, and holds count in the portfolio's friction line. A plan without `admit` is unaffected.

`zamu budget codex` reads Codex rollout limits. `zamu budget openrouter --min-usd 5` reads the OpenRouter key via `llm keys get openrouter` and checks remaining credit. By default, `zamu budget claude` asks devenv's `budget admit --json --all` for the machine-wide background-worker verdict. `budget check` gives per-account interactive advice; `admit --all` holds when any current account is held or unknown. A plan filters that shared meter reading to the accounts its unfinished build items would use, so another account's hold or missing reading does not change its verdict; a missing reading for an account it does use remains unknown. The board and watcher also omit budgets for engines with no unfinished build items. When devenv's `budget` is absent, or when `--projects`, `--allowance`, `--max-pct`, or `--reset` is supplied, `zamu budget claude` uses its legacy transcript estimate. Run `zamu budget claude --projects ~/.claude/projects calibrate 76` after reading 76% on Claude's usage page to set its allowance. For a known weekly reset, pass `--reset "Thu 17:00 UTC"`; without it the estimate uses a rolling seven-day window. `~/.config/budget/claude.toml` can set `[model_factors]` for `opus`, `sonnet`, and `haiku`; the defaults are 5, 3, and 1. The transcript figure is an estimate and needs recalibration if its model mix changes.

`zamu portfolio` shows machine slots and engine caps, admission and budget readings, watcher health and each plan's last tick. Plan lines are sorted by live workers and show process tree RSS, sampled CPU%, estimated session usage by engine, PM status, autolaunch, nearest deadline risk and user waits. Claude spend is in weighted tokens (`wtok`), and Codex spend is in raw tokens (`tok`); `?` means the measurement could not be made, `~` marks an estimate, and `+?` means some worker logs could not be read alongside a measured amount. The board ranks open asks and waiting workers by unfinished downstream items, then names active repo and pin conflicts across plans. `--json` provides the same facts for tools.

The portfolio also shows friction this week with changes from the previous UTC Monday to Sunday week: adopted hand-started workers, workers seen live after being gone, admission and budget holds with elapsed hours, waits crossing `nag_after`, reports filed from the PM pane, and verify reopens. It shows the three newest feedback observations. Feedback lives in `~/.local/state/zamu/feedback.jsonl`; the first feedback or portfolio read imports dated bullets from the old field notes once per bullet.

`zamu dashboard` gives Daniel the open asks and waiting items, worker windows and progress, late chains, and items landed since local midnight. It shows one count and PM liveness line for every plan, then details for the resolved plan; `--all` shows details for all plans. Git and GitHub probes that cannot be read appear as `?`.

House rules for the skill go in `~/.config/zamu/addendum.md` (or `ZAMU_ADDENDUM`), which the skill reads first and treats as more specific than itself.

## Development

```
uv run --no-project --python 3.11 --with pytest python -m pytest tests -q
```

`tests/test_acceptance.py` drives the real command against temp git repos and fake session-coord, tmux and gh. `skills/zamu/DESIGN.md` records the decisions and what has not been verified.
