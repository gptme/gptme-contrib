# gptodo

**Tasks as Markdown files in your git repository, and a command that says what to work on
next.** Each task is one file with a few lines of YAML on top. People and AI agents edit
the same files, every change shows up in `git diff`, and the list survives between
sessions.

```bash
uvx gptodo add "Write the README"
uvx gptodo next
```

**Status:** beta. Used daily by [gptme](https://github.com/gptme/gptme) agents; gptme does
not require it. The task commands (`add`, `status`, `ready`, `next`, `show`, `edit`,
`claim`, `lint`) are stable; the sub-agent and worktree commands are experimental.

## Contents

- [Install](#install)
- [The first day](#the-first-day)
- [Task files](#task-files)
- [Task states](#task-states)
- [Command reference](#command-reference)
- [Several agents](#coordinating-task-execution)
- [Configuration](#configuration)
- [How it fits with gptme](#how-it-fits-with-gptme)
- [More pages](#more-pages)
- [Development](#development)

## Install

Python 3.10 or newer:

```bash
uv tool install gptodo      # or: pipx install gptodo
```

The newest version, from the repository:

```bash
uv tool install git+https://github.com/gptme/gptme-contrib#subdirectory=packages/gptodo
```

Some features need extra tools:

| Feature | Needs |
|---------|-------|
| GitHub features (`generate-queue`, `fetch`, `sync`, `import --source github`, `check-waiting`, `worktree pr`) | [`gh`](https://cli.github.com/), authenticated |
| `import --source linear` | `LINEAR_API_KEY` |
| `spawn` (background sub-agents) | `tmux`, plus `gptme` or `claude` on `PATH` |
| `browse` | `fzf` (optional; falls back to a pager) |

## The first day

Start in any git repository. The first `add` creates the `tasks/` directory.

```bash
gptodo add "Write the landing page" --priority high
echo "Run lint and tests on every push." | gptodo add "Set up CI"   # piped text is the body
gptodo add "Fix the signup form" --next-action "Reproduce it on a phone"

gptodo next       # the one to start with
gptodo ready      # everything that can be started
gptodo status     # open work, by state; --full includes all task states
```

The file name is the task's ID, made from the title: `tasks/write-the-landing-page.md`.

```markdown
---
state: backlog
created: 2026-01-01T12:00:00.000000+00:00
priority: high
task_type: action
assigned_to: agent
---

# Write the landing page
```

**One task needs another.** `ready` and `next` leave out what cannot be started yet.

```bash
gptodo add "Send the newsletter"
gptodo edit send-the-newsletter --add requires write-the-landing-page
```

**A task waits for a date, or for somebody.**

```bash
gptodo add "Renew the domain" --wait 2027-01-15
gptodo edit set-up-ci --set state waiting --set waiting_for "Anna's access token"
gptodo add "Test on v2" --state waiting --waiting-for "live_event: v2 is out" --probe "gh release view v2"
```

**Work and finish.**

```bash
gptodo claim write-the-landing-page --agent alice   # state: active, assigned_to: alice
gptodo edit write-the-landing-page --set state done
git add tasks && git commit -m "Landing page is done"
gptodo next                                         # send-the-newsletter
```

Commit the finished task: once a repository has commits, a dependency counts as finished
only when its `done` is committed, so that nobody builds on work that exists in one
checkout only.

**Issues from GitHub** become tasks with a link back (needs [`gh`](https://cli.github.com/)):

```bash
gptodo import --source github --repo owner/repo --limit 10
```

### When something looks wrong

| You see | Do this |
|---------|---------|
| A task is missing from `ready` | `gptodo explain <id>` names the reason. |
| You renamed or deleted a task file | `gptodo check` lists tasks that still require the old ID, and tasks that wait for each other. |
| `Error reading tasks/x.md`, or a task is gone from `status --full` | `gptodo lint` names the file and the line. YAML allows no tabs. |
| `Task not found` | Use the file name, not the title. `gptodo list` shows them. |

### Details of `add`

`--wait` accepts a date or ISO datetime (for example `2099-01-15T09:30`),
keeps the task out of `ready` until that date/time, and does not change the
task's state. Datetimes accept an uppercase `T` or a space separator and an
optional timezone offset; malformed values are rejected before task creation.
`--wait` is rejected with `--state ready_for_review`, because review tasks
bypass wait gates. Use `--state todo` for deferred work instead.

A `wait:` date on a task that is still blocked (`waiting_for` or `state: waiting`)
is a re-check date, not a release. `gptodo ready --overdue` lists blocked tasks
whose `wait:` date or typed `gate.deadline` has passed, oldest first, without
releasing them; `--json`/`--jsonl` rows name the field in `gated_by` and the
gate's `gate_kind`.

Piped input is **body text**, not frontmatter. A leading `---` block whose keys
are task fields (`state`, `wait`, `priority`, ...) is refused with exit 2, because
they would be stored as inert body text; a block of unknown keys warns and is kept
as body. Set metadata with command flags or `gptodo edit --set` instead, or pass
`--allow-frontmatter-body` to keep the block as text.

## Task files

- **Location.** Tasks are `tasks/*.md` at the workspace root. gptodo looks for the root in
  this order: `GPTODO_TASKS_DIR` (or `--tasks-dir`), then `TASKS_REPO_ROOT`, then the
  nearest parent directory with a `gptme.toml`, then the nearest git repo that has a
  `tasks/` directory, then the nearest git repo, and finally the current directory.
- **Task ID.** The task ID is the filename without `.md`. Commands also accept a path such
  as `tasks/foo.md`.
- **Archive.** Files under `tasks/archive/` are not listed, but `requires:` references to
  them still resolve, so a dependency on an archived `done` task does not block.
- **Required fields.** Every task needs `state` and `created`. Everything else is optional.

A typical task:

```yaml
---
state: todo
created: 2026-01-01
priority: high              # high | medium | low
task_type: project          # project (multi-step) | action (single-step)
assigned_to: alice
tags: [infra, ci]
requires:                   # blocks readiness until each one is done/cancelled
  - write-project-readme
  - https://github.com/owner/repo/issues/42   # a closed issue counts as resolved (needs `fetch` + `--use-cache`)
next_action: "Draft the workflow file"
success_criterion: "CI green on master for 3 consecutive pushes"
tracking: [https://github.com/owner/repo/issues/42]
pool: general               # general | frontier, see --pool on ready/next
---
# Set up CI

## Subtasks
- [x] Pick a CI provider
- [ ] Add workflow file
```

Behaviour attached to particular fields:

- **Blocked work.** `requires:` lists task IDs or issue URLs. A task whose dependencies are
  not resolved has the virtual effective state `blocked` (see `gptodo effective <id>`).
  `depends:` is a first-class dependency field (`requires:` is an accepted alias);
  `blocks:` is a deprecated inverse-semantics alias.
- **Hidden until a date.** `wait: 2026-02-01` (a date or datetime) keeps a task out of
  `ready`/`next` until that time.
- **External blockers.** `waiting_for:` takes free text or structured conditions that
  `gptodo check-waiting` and `gptodo watch` can resolve automatically:
  ```yaml
  waiting_for:
    - type: pr_merged        # also: pr_ci, comment (with `pattern:`), time
      ref: "owner/repo#123"
  ```
- **Recurring tasks.** With `recur:` set, marking the task `done` re-parks it as `waiting`
  with the next `wait:` date instead of closing it. There are two kinds of rule:
  - **Counted from the day you finish:** `7d`, `24h`, and `weekly` and `monthly` for 7 and
    30 days.
  - **On fixed days, however late you finish or snooze:** `weekly mon`, `monthly 5`,
    `monthly last`, `yearly 12-27`, or a cron expression such as `0 0 1 */3 *` (quarterly), in
    local time. `monthly` takes a day from 1 to 28. Missed cycles are skipped.

  Completed checklist items reopen for the next cycle; fenced examples and documented
  skips remain intact. Cycle-specific skip decisions must be revisited manually.
- **Auto-unblock.** Marking a task `done` or `cancelled` updates the tasks that depend on
  it. If the `HOOK_TASK_DONE` environment variable names an executable, it is run as
  `$HOOK_TASK_DONE <task-id> <task-name> <repo-root>` for every task marked `done`, not
  for a cancelled one.

## Task states

Each state has a specific meaning, and that meaning is enforced. Problems start when an
agent uses `active` to mean "recently touched".

| State              | Meaning | In `ready`/`next`? |
| ------------------ | ------- | ------------------ |
| `draft`            | An in-progress plan, filed so it isn't lost but **not released** to agents. | No |
| `backlog`          | Queued, not yet triaged. Default for new tasks. | Yes |
| `todo`             | Triaged, unclaimed, and nothing blocks it. | Yes |
| `active`           | Someone is working on it **right now**. Should have `assigned_to` and `assigned_at` (set by `gptodo claim`). | Yes (already owned) |
| `waiting`          | Blocked on an external event such as a date, reply, approval, or merge. Should have `wait:` and/or `waiting_for:`. | No |
| `ready_for_review` | The work is done and awaits sign-off. | No (`ready --state ready_for_review`) |
| `someday`          | A parked idea that may never be picked up (GTD "someday/maybe"). | No |
| `done`             | Terminal. The work is merged or the criterion is met. | No |
| `cancelled`        | Terminal. Won't be done; the reason goes in the body. | No |
| `expired`          | Soft-terminal, set by `gptodo expire`. Can be revived to `backlog`/`todo`. | No |

`new` and `paused` are deprecated aliases that are still accepted with a warning. Both
normalize to `backlog`. **`paused` does not hold a task**: agents will claim it. File
unreleased plans as `draft`.

Common confusions:

- **`active` is not "touched recently".** It means an agent claimed the task and is
  executing it now. If nobody is driving the task, it belongs in `todo`, `waiting`, or
  `someday`.
- **`waiting` is for external blockers.** "Not started yet" is `backlog`/`todo`. "Blocked
  on another task" is expressed with `requires:`, which gptodo turns into an effective
  `blocked` state.
- **`someday` is not `backlog`.** `backlog` means "we'll get to this", while `someday`
  means "maybe never". `draft`, `someday`, `waiting`, `ready_for_review` and terminal tasks
  cannot be claimed.

## Command reference

Every command has `--help`. The top-level options are `-v/--verbose` and
`--tasks-dir PATH`.

**Viewing and selecting work**

| Command | What it does |
|---------|--------------|
| `status [--compact\|--full] [--summary] [--issues] [--json] [--github]` | Overview grouped by state. Tasks default to `--compact` (backlog/todo/active/ready_for_review); `--full` includes all task states. Both retain the five-item backlog preview and any pool filters. Use `list --limit 0` or `status --json` to enumerate every matching task. Other types (`--type` / `--all`, including `tweets` and `email`) default to full output. `--json` always includes every state. |
| `list [--sort state\|date\|name\|completion] [--active-only] [--context @tag] [--json\|--jsonl]` | Table of tasks. |
| `ready [--state ...] [--json\|--jsonl] [--skip-claimed] [--use-cache]` | All unblocked tasks. `--state` takes `backlog`, `todo`, `active`, `ready_for_review`, `someday`, `draft`, `both` (the default: backlog+todo+active) or `actionable`. |
| `next [--limit N] [--order priority\|unblock] [--skip-claimed] [--json]` | The highest-priority ready task, or a simulated sequence of N tasks (see [more pages](#more-pages)). |
| `show <id> [--render]` | One task's metadata and body. |
| `browse [--all] [--state S] [--project P] [--no-fzf]` | Interactive browser (fzf, or a pager). |
| `tags [--state S] [--list] [TAG...]` | Tag counts; `--list` also lists the tasks under each tag. |
| `stale [--days 30] [--state active\|...\|open\|all]` | Tasks without a change (git commit, `modified`, or the mtime of a file with uncommitted edits) for that long. `--state open` covers every unfinished state. Only reports. |
| `effective <id>` / `explain <id>` | Why a task is or isn't ready: its effective state, and each readiness filter in turn. |
| `plan <id>` | What finishing this task would unblock. |

`list`, `ready`, `next` and `loop` show only the `general` pool by default. Pass
`--pool all` or `--pool frontier`, or `--exclude-pool frontier`. A task is in the
`frontier` pool if it sets `pool: frontier`, has a `frontier-` ID prefix, or has a
`frontier` tag.

**Editing**

| Command | What it does |
|---------|--------------|
| `add "Title" [--priority] [--tags a,b] [--state] [--type action\|project] [--assigned-to]` | Create a task. Text piped on stdin becomes the body. |
| `edit <id>... --set F V \| --add F V \| --remove F V \| --set-subtask "text" done\|todo [--force] [--allow-pending]` | Change frontmatter or checkboxes. Several IDs can be given at once. Repeat `--set-subtask` for a batch: each selector must match exactly one checkbox in every target, and no two selectors may address the same checkbox. Invalid selectors or unresolved checkboxes on a done transition reject the whole invocation with nonzero status before any file is written. Partial text matches remain supported. `--set F none` clears a field, and `tag`/`dep` are shorthands for `tags`/`depends`. |
| `claim <id> [--agent NAME]` | Set `active`, `assigned_to` and `assigned_at`. Running it again with the same owner does nothing. |
| `subtask <parent> -n a -n b [--mode parallel\|sequential\|fan-out-fan-in]` | Split a task into child task files (`spawned_from` / `spawned_tasks`). |
| `expire [--days N] [--state S] [--dry-run] [--json]` | Auto-expire long-quiet tasks (see [more pages](#more-pages)). |
| `archive [--older-than N] [--state S] [--limit N] [--dry-run] [--json]` | Move old done/cancelled/expired tasks to `tasks/archive/` (see [more pages](#more-pages)). |

**Integrity**

| Command | What it does |
|---------|--------------|
| `check [--fix] [FILES...]` | Check integrity and relationships, such as broken references and unparseable frontmatter. |
| `lint [--json] [--strict] [FILES...]` | Find frontmatter schema errors and unknown or deprecated fields. |
| `transitions [--json]` | The state-transition table. |
| `dep tree <id> [-f ascii\|mermaid] [-d up\|down\|both]`, `dep check`, `dep dag [--no-power]` | Dependency trees, cycle detection, and the whole-workspace graph with unblocking-power scores. |
| `checker <id> [--poll]` | Verify subtask completion, dependency resolution and state validity for a task. |

**External trackers**

| Command | What it does |
|---------|--------------|
| `fetch [--all] [URL...]` | Cache issue/PR states in `state/issue-cache.json`. `ready`, `next` and `sync` read the cache with `--use-cache`. |
| `sync [--update] [--light\|--full] [--changes-only]` | Compare task states with their linked GitHub issues and optionally update the tasks. |
| `import --source github --repo owner/repo [--label L] [--assignee me]` / `import --source linear --team KEY` | Create placeholder tasks from issues. Issues that already have a task, live or archived, are skipped. |
| `check-waiting [--fix]` / `watch [--interval 300] [--once]` | Resolve structured `waiting_for:` conditions, once or as a loop. |
| `generate-queue [--workspace .] [--github-username U] [--user U]` | Write `state/queue-generated.md`: the 5 top high/urgent tasks plus high/urgent GitHub issues (`priority:high` / `priority:urgent` labels). |

**Multi-agent and sub-agents** (experimental)

| Command | What it does |
|---------|--------------|
| `agents [--all] [--cleanup] [--json]` | Agents registered in `state/agents/`, by heartbeat. |
| `run <id>` / `spawn <id>` `[--backend gptme\|claude] [--type general\|explore\|plan\|execute] [--model M] [--prompt P]` | Run a sub-agent on a task, in the foreground or in the background (tmux). Session records go in `state/sessions/`. `--coordination` tells the agent how to claim work and message other agents; it needs [gptme-coordination](https://github.com/gptme/gptme-contrib/blob/master/packages/gptme-coordination/README.md#install). |
| `sessions [--status S]`, `output <session>`, `kill <session>`, `cleanup-sessions` | Manage spawned sessions. |
| `loop [-n 5] [--parallel N] [--dry-run]` | Work through ready tasks with sub-agents. |
| `worktree create <id> [--base origin/master]`, `list`, `status`, `pr`, `merge`, `remove`, `cleanup` | Per-task git worktrees under `.worktrees/` for isolated agent work. |

## Coordinating task execution

The legacy task-file lease commands (`lock`, `unlock`, `locks`) and Python
module `gptodo.locks` were removed. Use [gptme-coordination](https://github.com/gptme/gptme-contrib/blob/master/packages/gptme-coordination/README.md)
for execution leases. All workers must use the same coordination database and
key. From the workspace root, with `worker-a` as a unique session ID:

```sh
gptme-coordination --db state/coordination/coord.db work-claim worker-a cascade:task:my-task --ttl 60
```

Proceed only if the claim succeeds. The `cascade:task:` prefix and database path
above are what `gptodo ready --skip-claimed` reads. Use `gptodo claim my-task`
separately to update task state and assignment, then `work-complete` (or
`work-abandon` if stopping without finishing) with the same DB, worker, and key.
The TTL is in minutes; make sure the lease covers the work. Legacy lock files are
not migrated. The short-lived task-write locks are unchanged.

## Configuration

| Variable | Effect |
|----------|--------|
| `GPTODO_TASKS_DIR` / `--tasks-dir` | Use this tasks directory. Its parent becomes the workspace root. |
| `GPTODO_TASKS_PATH` | Read several named stores as one list: `name1=dir1:name2=dir2`. `list`, `status`, `ready`, `next` and `check-waiting` cover every store, tag each task with its `store` (JSON field, `store:id` in text) and resolve plain `requires` ids within the same store first. Writes stay in the owning store: `show`/`edit`/`claim` route a plain id to the store holding it (address a colliding id as `store:id`), `add --store NAME` creates there (default: the first store; prints `store:id`), and `archive --store NAME` sweeps one store. A written store's directory must be named `tasks`. `GPTODO_TASKS_DIR` takes precedence. |
| `TASKS_REPO_ROOT` | Start root detection from this path. The `agents` command uses it directly as the root, defaulting to the current directory. |
| `GPTODO_AGENT_NAME` | Default owner for `claim` and `add`. Without it, gptodo uses `[agent].name` from `gptme.toml`, then `agent`. |
| `GPTODO_STRICT_TRANSITIONS=1` | Refuse illegal state transitions instead of warning. |
| `GPTODO_EXPIRE_DAYS` | Default `--days` for `expire`. |
| `GPTODO_ARCHIVE_DAYS` | Default `--older-than` for `archive`. |
| `GPTODO_EXTRA_FRONTMATTER_FIELDS` | Extra allowed frontmatter fields, comma- or space-separated. |
| `GPTODO_NO_CACHE=1` | Parse every task file again instead of using the parse cache. |
| `HOOK_TASK_DONE` | Executable run when a task is marked `done`. |
| `GITHUB_USERNAME` | Assignee boost for `generate-queue`. |
| `LINEAR_API_KEY` | Required for `import --source linear`. |

gptodo writes its runtime state under `state/` in the workspace: `issue-cache.json`,
`agents/`, `sessions/` and `queue-generated.md`. Add the volatile parts to
`.gitignore`.

Parsed task files are cached in `$XDG_CACHE_HOME/gptodo` (default `~/.cache/gptodo`),
one file per tasks directory. A changed task is always read again, and the files are safe to
delete. Whenever it caches a directory for the first time, gptodo also removes cache files
not used for 30 days and all but the 64 most recently used. It ignores a cache file that
another user owns or can write to, but believes any file your own user wrote there, so keep
the directory private to you. Windows has no ownership check, so nothing is cached there.
A cache is only used by a process whose local time follows the same rules, so changing the
timezone or its rules leads to one fresh parse.

## How it fits with gptme

| Piece | Role |
|-------|------|
| [gptme-agent-template](https://github.com/gptme/gptme-agent-template) | The agent workspace template. Its [`TASKS.md`](https://github.com/gptme/gptme-agent-template/blob/master/TASKS.md) and `tasks/` directory follow gptodo's conventions out of the box. |
| [gptme-gptodo](https://github.com/gptme/gptme-contrib/blob/master/plugins/gptme-gptodo/README.md) | A gptme plugin that wraps the gptodo CLI as Python functions so a "coordinator" agent can delegate work to sub-agents. |
| [gptme-coordination](https://github.com/gptme/gptme-contrib/blob/master/packages/gptme-coordination/README.md) | SQLite-based multi-agent coordination. `gptodo ready --skip-claimed` reads its claims from `state/coordination/coord.db`. Without that database, the flag has no effect. |
| [gptmail](https://github.com/gptme/gptme-contrib/blob/master/packages/gptmail/README.md) | The companion communication package (email and agent-to-agent messaging). It is independent of gptodo. |

## More pages

- [State transitions](https://github.com/gptme/gptme-contrib/blob/master/packages/gptodo/docs/state-transitions.md): which state may follow which, and what `done` requires
- [Waiting](https://github.com/gptme/gptme-contrib/blob/master/packages/gptodo/docs/waiting.md): typed gates, `gate watch`, `gate sweep`, `triage`
- [Machine-readable output](https://github.com/gptme/gptme-contrib/blob/master/packages/gptodo/docs/machine-output.md): `--json`, exit codes, `next --limit`
- [Housekeeping](https://github.com/gptme/gptme-contrib/blob/master/packages/gptodo/docs/housekeeping.md): `expire`, `archive`, `lint` in CI, your own fields
- [Python API](https://github.com/gptme/gptme-contrib/blob/master/packages/gptodo/docs/python-api.md): `gptodo.lifecycle.mutate_task`

## Development

```bash
cd packages/gptodo
make test        # pytest
make typecheck   # mypy
```

`scripts/tasks.py` at the root of gptme-contrib is a deprecated wrapper around this CLI.
Replace calls to it with `gptodo`; the commands are the same.
