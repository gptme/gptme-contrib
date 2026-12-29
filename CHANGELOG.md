# Agent changelog

Written for agents that pin this repo as a submodule. A pin bump moves code;
it does not tell an agent which new hooks, env vars, config keys, or migrations
to adopt. This file does.

**Code-only changes do not need an entry.** No row means action class `none`.
Add a row when an existing agent must or should *do* something after pulling
the new pin.

After a bump, print the new action items (`OLD` and `NEW` are the previous and
current gitlink SHAs). From the agent workspace root, with the submodule at
`gptme-contrib/` (adjust the path if yours differs):

```txt
python3 gptme-contrib/scripts/print-agent-changelog.py OLD NEW
```

The printer emits `recommended` and `required` rows by default (`--all`
includes `optional`). File those as tasks in the agent workspace.

## Action classes

| Class | Meaning |
|-------|---------|
| `optional` | New capability. Adopt if useful. |
| `recommended` | Safety or hardening. Adopt unless there is a reason not to. |
| `required` | Breaking change or migration. Must act. |

## Entry format

Newest first, below [Entries](#entries). The heading date is UTC. Editing an
existing row (heading, Action or Do) prints it again on the next bump.
Everything from `Do` to the next heading is the instruction, so do not add notes
or footers between entries or after the last one.

````markdown
## YYYY-MM-DD - short title

- **Action:** optional | recommended | required
- **Do:** one or two lines of what the agent should do
````

## Entries

## 2026-12-29 - `gptme-sessions prune` also removes eval and subagent transcripts

- **Action:** recommended
- **Do:** if you run `gptme-sessions prune --apply`, on a schedule say, check that you can do without the raw
  transcripts of eval runs (`gptme-evals-*`) and Claude Code subagents. Since the index covers them
  (2026-12-27), `prune` deletes the ones that are in the bundle or receipt you give it. Before, it left them
  on disk. Run it without `--apply` first to see what would go. To keep them, copy them elsewhere before you
  prune by bundle (`seal` always packs them), or leave them out of the receipt.

## 2026-12-27 - gptme-sessions reads extra log roots from a config file

- **Action:** optional
- **Do:** if you pass the same `--root` or `--archive` to `gptme-sessions` every time, or set
  `GPTME_CC_EXTRA_PROJECTS_DIRS` or `GPTME_EXTRA_LOGS_DIRS`, you can list those directories in
  `~/.config/gptme-sessions/config.toml` instead. See "Extra roots" in `packages/gptme-sessions/README.md`.
  The variables keep working.

## 2026-12-27 - The session index covers subagents and evals

- **Action:** recommended
- **Do:** run `gptme-sessions index` once; it rebuilds the whole index. Counts over `sessions` in
  `gptme-sessions sql` go up. For the rows it held before, add `WHERE session_id NOT LIKE '%gptme-evals-%'
  AND NOT (harness = 'claude-code' AND parent_reason IS 'subagent')`. `search` and `refs` leave out
  evals unless you pass `--kind`; subagents appear with their parent, and `--no-subagents` drops them.

## 2026-12-26 - Codex signals use the shared result decoder

- **Action:** recommended
- **Do:** Treat installation of this change as a Codex grade/reward boundary. Signals now count failures in all command results, recover PR creation completed by polls inside `exec`, and decode commit output consistently. A later successful command no longer hides an earlier failed command, so historical heuristic grades may decrease even without a behavior change. Keep the regimes separate when you compare grades. `gptme-sessions regrade` does not help here: it updates the outcome and fills in missing deliverables and duration, but keeps a stored grade. See `packages/gptme-sessions/README.md` (Codex signal semantics).

## 2026-12-20 - session ledger moved to gptme-session-records

- **Action:** required
- **Do:** If your workspace links single contrib packages (`packages/X -> ../gptme-contrib/packages/X`) and one of them is `gptme-runloops`, `gptme-dashboard`, `gptme-activity-summary` or `gptme-daily-briefing`, add `packages/gptme-session-records -> ../gptme-contrib/packages/gptme-session-records` in the same commit as the pin bump, then run `uv lock` and `uv sync`. Without the link every `uv run` in the workspace fails to resolve; linking it before the bump fails too, because the target does not exist yet. `gptme_sessions.<module>` imports keep working. Logger names do change: the moved modules log as `gptme_session_records.<module>`, so move any level, handler or filter you set on `gptme_sessions.*` for them. If you install `gptme-sessions` on its own and use its record commands (`stats`, `sync`, `judge`, ...), install `gptme-session-records` as well.

## 2026-12-20 - gptodo gate sweep --ungated-interval

- **Action:** optional
- **Do:** If a `gptodo gate sweep` timer probes legacy waiting tasks with no `gate:` only for the receipt, pass `--ungated-interval 1h` (or longer) so those report-only probes run less often than `--event-interval`; the agent's own releaser can own them. Behaviour is unchanged without the flag.

## 2026-12-06 - gptme-user-memories plugin retired

- **Action:** required
- **Do:** If you use `gptme-user-memories`, uninstall it from gptme's Python environment (`pip uninstall gptme-user-memories`, or `pipx uninject gptme gptme-user-memories` for a pipx-installed gptme); installed entry-point plugins can still auto-load after their source is removed. Remove `gptme_user_memories` / `user_memories` from `[plugins] enabled` and its directory from `[plugins] paths` in your `gptme.toml` or `~/.config/gptme/config.toml`, and drop any scheduled `gptme-user-memories` backfill job. Stop reinstalling/upgrading its removed git-subdirectory install target. Your existing `~/.config/gptme/user-memories/*.md` files are left alone and can still be included through user-config `[prompt] files`. Save new user facts through gptme's built-in memory (`memory` tool or `gptme-util memory save`); configure each harness to read the same memory directory.

## 2026-12-06 - gptme-cc-memory retired

- **Action:** required
- **Do:** If you use `gptme-cc-memory`, remove calls to `gptme-cc-memory-prompt-submit`, `gptme-cc-memory-stop-hook` and `gptme-cc-memory-extract` from your Claude Code `UserPromptSubmit`/`Stop` hooks (including `.claude/settings.json` and `.claude/settings.local.json`) and any scheduled jobs. The package and its git-subdirectory install target have been removed; stop reinstalling/upgrading that target, or pin the install to a pre-removal commit if you still need it. Keep your existing memory files; this retirement does not require deleting them.

## 2026-12-03 - bobutils import alias removed

- **Action:** required
- **Do:** Replace `bobutils` imports with `gptme_agent_utils` (same module names), and replace any `packages/bobutils` symlink, uv workspace source, `sys.path` or `pythonpath` entry with `packages/gptme-agent-utils`. Find them with `git grep -n bobutils`.

## 2026-12-02 - git-safe-commit --scope-only

- **Action:** optional
- **Do:** To commit your own paths from a checkout other sessions have left dirty, run `git-safe-commit --scope-only <paths> -m "..."` instead of `--no-verify`. See `scripts/git/README.md`.

## 2026-11-27 - Agent changelog convention

- **Action:** recommended
- **Do:** After each gptme-contrib pin bump, run `python3 gptme-contrib/scripts/print-agent-changelog.py OLD NEW` (adjust to your submodule path) and file any printed rows as tasks in the agent workspace.
