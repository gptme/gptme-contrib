# Housekeeping: expire, archive, lint

What keeps a task list of hundreds usable. Back to the [README](../README.md).

## Auto-expire

Without cleanup, the queue keeps growing. `gptodo expire` finds tasks in `backlog`/`todo`
that nobody touched for `--days` days (default 90, or `GPTODO_EXPIRE_DAYS`) and moves them
to `expired`. It stamps `expired_from` and `expired_at` on each one.

```bash
gptodo expire --dry-run                    # preview
gptodo expire --days 60 --state backlog    # tighter window, backlog only
gptodo expire --state someday              # someday is only reaped when named
gptodo edit <task> --set state backlog     # revive (no --force needed)
```

It skips:

- live states (`active`, `waiting`, `ready_for_review`)
- tasks with `recur:`
- tasks with a future `wait:` date
- tasks with `priority: high` or `urgent`, or a `value:` of any kind but `internal`
- tasks that an unfinished task depends on, even if that one expires in the same run: a
  quiet chain of dependencies goes one task per run, so nothing loses its prerequisite.
  A `someday` or `draft` task counts as unfinished too. Tasks that depend on each other in
  a circle don't keep each other: the circle expires as a whole once nothing else holds
  one of them. If one of them is edited during the run, all of them stay

The clock is the latest of `created`, the task's last change (the `modified` field, file
mtime or last git commit) and a `wait:` date that has passed, all in UTC. So a task that
returns to the queue gets a full window, however it got there. A bulk reformat or a fresh
clone also restarts the clock: `expire` would rather keep a task too long than reap one
that was just touched. `--json` reports the clock as `quiet_since` and `quiet_days`.

## Archiving finished tasks

Finished tasks pile up in `tasks/` and slow down every scan. `gptodo archive` moves
terminal tasks (`done`, `cancelled`, `expired`) that finished at least `--older-than` days
ago (default 7, or `GPTODO_ARCHIVE_DAYS`) into `tasks/archive/`. Tracked files are moved
with `git mv`, others with a plain rename. Nothing is committed.

```bash
gptodo archive --dry-run                          # preview
gptodo archive                                    # move everything eligible
gptodo archive --older-than 30 --state done --limit 200
gptodo archive --json
```

Age is measured in UTC from `completed`, which gptodo stamps when a task becomes `done` or
`cancelled` (`expired_at` for expired tasks). Date-only and naive values count as UTC; a
value that doesn't parse keeps the task in place. Older tasks without that field use their
last change instead: the latest of the `modified` field, file mtime and last git commit.
Creation age is never used. A fresh clone resets mtimes, so such tasks wait a full window.

Archived tasks keep working as dependencies: `check`, `ready`, `next`, `explain`,
`checker` and auto-unblock resolve `tasks/archive/**` by name, and `show <name>` falls back
to the archive. They no longer appear in `status`, `list` or `ready`.

A task stays in place when:

- it isn't in a selected terminal state, or it has `recur:`
- a non-terminal task lists it in `spawned_tasks`, or names it as `parent` or
  `spawned_from` (fan-in completion only looks at live tasks)
- a task that stays in `tasks/` links to its file (`check` would report a broken link)
- a file with the same name already exists anywhere under `tasks/archive/` (never
  overwritten; reported under "Kept in place")

`requires`/`depends` don't keep a task in place, since they resolve from the archive.
Relative links inside a moved file are rebased so they still resolve from
`tasks/archive/`, and links in files already under `tasks/archive/` that point at a task
moved now are repointed (and staged if tracked). Links in other files are not rewritten.
Running it again only picks up newly eligible tasks. `--json` reports `archived`,
`skipped` (with reasons), `relinked` and `errors`; the exit code is 1 if any move failed.

## Frontmatter schema and `lint`

The supported fields are listed in `KNOWN_FRONTMATTER_FIELDS` in
[`src/gptodo/utils.py`](../src/gptodo/utils.py). `gptodo lint` warns about anything outside
that set and about known bad fields such as `modified`, `updated_at`, `owner` (use
`assigned_to`) and `discovered_from` (use `discovered-from`). Each warning names the
alternative.

```bash
gptodo lint                  # all tasks
gptodo lint tasks/foo.md     # one file
gptodo lint --strict         # non-zero exit on warnings (for CI / pre-commit)
```

For pre-commit, pass the staged filenames to a single schema hook (no separate
`gptodo check` scan of unrelated tasks). From an agent workspace with the contrib
submodule:

```yaml
- id: validate-task-frontmatter
  name: Lint staged task frontmatter
  entry: uv run --no-project --with ./gptme-contrib/packages/gptodo gptodo lint
  language: system
  types: [markdown]
  files: ^tasks/(archive/)?[^/]+\.md$
  exclude: ^tasks/(templates|video-scripts|agent-setup-interview)/
  pass_filenames: true
```

This installs gptodo from the workspace's submodule pin instead of relying on a
possibly stale global installation. Structural errors (including malformed YAML)
fail the hook; unknown/deprecated fields remain warnings unless `--strict` is
requested. The legacy `scripts/precommit/validate_task_frontmatter.py` entry point
remains supported and delegates task validation to this same schema.

A `modified:` timestamp is deliberately not part of the schema. Every edit path would have
to keep it up to date, and the same information is free from
`git log -1 --format=%ai tasks/foo.md`. Warnings never reject a task. The linter only
pushes towards the schema.

**Workspace-specific fields.** Fields specific to one workspace can be registered so they
lint clean and can be set with `gptodo edit`. Use either of these:

```toml
# pyproject.toml at the workspace root
[tool.gptodo]
extra_frontmatter_fields = ["review_owner", "premise_check"]
```

```bash
export GPTODO_EXTRA_FRONTMATTER_FIELDS="review_owner,premise_check"
```
