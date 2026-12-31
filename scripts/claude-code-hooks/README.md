# Claude Code Hooks for gptme Agent Workspaces

Claude Code hook scripts that bring gptme's lesson injection system into
Claude Code sessions.

## `match-lessons.py` — Keyword-based Lesson Injection

Brings gptme's lesson injection system into Claude Code sessions. Keyword
matching and BM25 scoring are delegated to `gptme_rag.lesson_matcher`; this
script is the Claude Code harness wrapper: workspace discovery, Thompson
sampling, holdout/dropout, session dedup, and the
`additionalContext` envelope.

When you open a CC session in a gptme agent workspace, this hook automatically
injects relevant lessons as `additionalContext` based on:

- **UserPromptSubmit**: matches the user's prompt text (fires once at session start)
- **PreToolUse**: matches tool inputs (file paths, shell commands, search patterns,
  `SendMessage` text to peer agents)
  and recent transcript output — so lessons fire on *what just happened*

### Features

- Keyword and wildcard matching via `gptme_rag.lesson_matcher`
- BM25 semantic scoring (same library used by gptme's native lesson matcher)
- `session_categories` gating (restrict a lesson to specific session types)
- Per-session deduplication (each lesson injected at most once per session)
- Thompson sampling re-ranking (lessons that help more get higher priority)
- PreToolUse cooldown throttle (15s) to avoid excessive context injection
- Self-referential match prevention (strips `<system-reminder>` blocks)
- Fixed-prompt window: prompt-time matching sees only lines not already seen in
  the last 20 prompt events (per-run ids normalized), so a launcher's boilerplate
  cannot pin the same documents into every run — see
  [Launcher adoption](#launcher-adoption)
- Byte budgets: at most 8,000 bytes of lesson text per event and 24,000 per
  session by default; see [Byte budget](#byte-budget)

### Installation

1. Copy (or symlink) the hook into your agent workspace:

    ```sh
    # Option A: copy
    cp scripts/claude-code-hooks/{match-lessons.py,shell_match_text.py,transcript_window.py,lesson_pointer.py} /path/to/workspace/.claude/hooks/

    # Option B: symlink (picks up updates automatically)
    mkdir -p /path/to/workspace/.claude/hooks
    ln -s $(pwd)/scripts/claude-code-hooks/match-lessons.py \
          /path/to/workspace/.claude/hooks/match-lessons.py
    ```

2. Register the hook in your workspace Claude Code settings
   (`/path/to/workspace/.claude/settings.json`):

    ```json
    {
      "hooks": {
        "UserPromptSubmit": [{
          "hooks": [{
            "type": "command",
            "command": "\"$CLAUDE_PROJECT_DIR/.venv/bin/python3\" \"$CLAUDE_PROJECT_DIR/.claude/hooks/match-lessons.py\"",
            "timeout": 10
          }]
        }],
        "PreToolUse": [{
          "matcher": "Read|Bash|Grep|WebFetch|WebSearch|SendMessage",
          "hooks": [{
            "type": "command",
            "command": "\"$CLAUDE_PROJECT_DIR/.venv/bin/python3\" \"$CLAUDE_PROJECT_DIR/.claude/hooks/match-lessons.py\"",
            "timeout": 10
          }]
        }]
      }
    }
    ```

3. Ensure your workspace has a `gptme.toml` with `[lessons] dirs` configured.
   The hook reads lesson directories from there (same as gptme's config).

4. Install `gptme-rag` in that same workspace venv, not only in a global tool
   environment. For example, from the workspace root:

    ```sh
    uv venv .venv
    uv pip install --python .venv/bin/python3 ./gptme-contrib/packages/gptme-rag
    .venv/bin/python3 .claude/hooks/match-lessons.py --self-check
    ```

   The self-check needs no stdin and exits non-zero if the matcher cannot be
   imported or none of the configured lesson directories exists. Run it after
   submodule/dependency updates or from a daily workspace health check. It checks
   installation health, not whether a particular prompt will match a lesson.

   Normal hook calls remain fail-open. An import failure prints one warning to
   stderr per invocation and marks the final receipt with
   `reason: dependency_missing`, rather than masquerading as `no_match`.
   Independent keyword-memory matching still runs: the receipt measures zero
   bytes when nothing is injected, or the actual emitted bytes for memory hits.

### Workspace Auto-Discovery

The hook walks up from its own location to find the workspace root (the directory
containing `gptme.toml`). All state directories are derived from the workspace root:

| Path | Purpose |
|------|---------|
| `workspace/state/lesson-thompson/` | Thompson sampling bandit state |
| `workspace/state/lesson-trajectories/` | Trajectory logs for analysis |

These are created automatically on first use. If your workspace has no TS state yet,
lessons are ranked by keyword matches alone (neutral prior = 0.5).

### Configuration

The hook reads lesson directories from `gptme.toml`:

```toml
[lessons]
dirs = [
    "lessons",
    "gptme-contrib/lessons",
]
```

Tunable constants (edit at the top of the script):

| Constant | Default | Description |
|----------|---------|-------------|
| `PRETOOL_COOLDOWN_SECONDS` | 15 | Minimum seconds between PreToolUse matches |
| `MAX_PROMPT_LESSONS` | 5 | Max lessons injected per UserPromptSubmit |
| `MAX_PRETOOL_LESSONS` | 3 | Max lessons injected per PreToolUse |
| `TS_WEIGHT` | 1.0 | Thompson sampling re-ranking weight |

Environment overrides:

| Variable | Default | Description |
|----------|---------|-------------|
| `MATCH_LESSONS_PROMPT_REPEAT_WINDOW` | `20` | Prompt events before a seen prompt line is matched again; `0` disables the fixed-prompt window |
| `MATCH_LESSONS_HOOK_BUDGET` | `8.0` | Internal wall-clock budget in seconds before degrading to empty output |
| `MATCH_LESSONS_EVENT_BYTES` | `8000` | Max bytes of injected lesson text per hook event; `0` disables |
| `MATCH_LESSONS_SESSION_BYTES` | `24000` | Max bytes of injected lesson text per session; `0` disables |
| `MATCH_LESSONS_UNKNOWN_CATEGORY` | `exclude` | What happens to lessons with `session_categories` when the session has no category (see [Session categories](#session-categories)); `include` lets them match |

#### Session categories

The category comes from the first of `CASCADE_CATEGORY`, `CASCADE_EXECUTION_CATEGORY`,
`GRADE_CATEGORY` and `WORKER_CATEGORY` that is set. If your launcher sets none of them,
lessons with `session_categories` never match, including many in `gptme-contrib/lessons`.
In that case set `MATCH_LESSONS_UNKNOWN_CATEGORY=include`, for example under `"env"` in
`.claude/settings.json`. Sessions that have a category are not affected.

### Byte budget

The count caps above bound how many documents are injected, not how large they
are. The byte budgets bound the UTF-8 size of the emitted `additionalContext`
(heading included):

- Lessons are kept whole, first-fit in the hook's priority order. A lesson that
  does not fit is skipped for this event and a later, smaller one may still fit.
  A lesson is never truncated.
- A lesson over the per-event or whole session budget on its own is injected as its
  `## Rule` plus its path, and such a skill as its description plus its path,
  once per session, because the body could never be shown. The pointer heading
  is marked `oversized` so transcript recovery preserves deduplication if the
  session state file is lost; ordinary tool-time pointers still allow a later
  prompt to show the full body. A lesson without a `## Rule` section and a memory
  are dropped.
- A lesson larger than the remaining session budget is dropped. If nothing fits,
  the event injects nothing and its receipt has `reason: "byte_budget"`.
- Skipped lessons are **not** marked injected, so a later event can still inject
  them while session budget remains.
- The session total is kept in the per-session state file (`budget_bytes`) and
  updated under a per-session file lock, so parallel tool-call hooks of one
  session do not both spend the same remainder. The lock is best-effort: a
  holder stuck for more than 2 seconds lets the update proceed unlocked rather
  than hang the hook.
- Receipts (`cc-session-<id>-lessons-receipts.jsonl`) of events that ran the
  budget carry `budget_dropped` (lessons skipped for size) and `session_bytes`
  (session total after this event).
- Fail-open: if budget accounting raises, the event injects untrimmed and its
  receipt carries `budget_error: true`. Those bytes are not added to the
  session total, so a state file that stays unwritable leaves the budget
  unenforced rather than blocking injection.

Set both variables to `0` to restore the previous, unbounded behaviour.

### Launcher adoption

**No launcher change is required.** Autonomous launchers (Bob's `autonomous-run.sh`,
`gptme`, Codex, Grok) send a fixed boilerplate prompt on every run, and every run
is a new session, so per-session dedup can never see the repeat. The hook keeps a
rolling window of prompt *lines* per workspace in `/tmp/claude-lesson-match/`
instead. Real launcher prompts are never byte-identical (session label, UUIDs,
journal basename, deadline time, a few varying bullets), so each non-blank line
is normalized before hashing: UUIDs, `HH:MM[:SS]` times, digit-bearing segments of
`-`/`_`/`.`/`/`-joined identifiers (`bob-autonomous-claude-code-4107`,
`autonomous-session-883d.md`) and standalone mixed hex (`883d`, `2f8387ce`)
become placeholders. Standalone plain numbers are kept, so "fix issue 123" and
"fix issue 456" stay distinct. Each line hash includes the resolved project
`cwd`, `GPTME_CURRENT_REPO`, session category, harness, and parsed
`HOLDOUT_LESSONS`, so different matching scopes (including experiment holdout
arms) do not suppress each other:

- a prompt whose every line was seen within the window skips prompt-time
  matching and receipts `{outcome: empty, bytes: 0,
  reason: fixed_prompt_repeat}`;
- a prompt with some seen lines is matched on its novel lines only, so
  event-specific text (a bound work item, a changed bullet) still drives
  matching instead of being drowned by boilerplate under the prompt-time cap;
- `UserPromptSubmit` receipts carry `prompt_lines` / `prompt_novel_lines`
  (distinct normalized lines) so the effect is measurable per session;
- `PreToolUse` matching and task-text matching are untouched — the tool channel is
  where lessons relevant to the work actually come from;
- a seen line does **not** refresh its stored position, so boilerplate is
  matched again after `window` events instead of being blocked forever;
- `MATCH_LESSONS_PROMPT_REPEAT_WINDOW=0` restores the previous behaviour.

Stable `flock` sidecars serialize matching/emission only for the same scoped
prompt. Distinct prompts and matching scopes can run concurrently; a short
workspace-wide lock protects state reads and commits, never matching or selector
execution. Each commit merges fresh state so parallel completions retain each
other's hashes and event counts. Two *different* prompts that share lines and
overlap may both treat the shared lines as novel (an extra injection, never a
lost one). The window counts successfully completed prompt
events and is committed only after processing and output complete normally
(including a successful empty decision). A timeout, exception or killed process
does not mark the prompt processed; the next call can retry. Waiting for a lock
shares the hook's existing time budget. Once matching
has completed, the internal alarm is disarmed before writing the final response;
post-output session/window bookkeeping cannot append a timeout response to it.
The post-output workspace lock reacquire is bounded (`LOCK_NB` with a 0.5s
retry): if another process still holds it after that, the commit is skipped
rather than hanging after the budget is disarmed. Extra injection on the next
identical prompt is the fail-open path.
Expired scoped-prompt lock sidecars are unlinked after a successful commit when
they are not currently held, so inode use tracks the live window rather than
every historical prompt. After acquiring a scoped lock, an opener checks that
its device/inode still matches the pathname and retries if pruning removed or
replaced it. Waiting on an expired inode therefore cannot bypass serialization.
Session dedup is saved only after successful emission. Authorized selector
sessions retain the user query even on a suppressed prompt, so subsequent tool
selection still has the user's intent. State I/O errors fail open, leaving normal
matching available rather than suppressing it. On platforms without `fcntl`
(including native Windows), the repeat window is disabled rather than disabling
the hook; ordinary matching still runs.

The window is per workspace, so several agents sharing `/tmp` do not suppress each
other. Interactive sessions are affected too: a line already sent within the
window (the identical prompt twice in a row, or the same error pasted again) is
not matched again until it ages out (a deliberate trade for the measured
saturation — 5 distinct documents, 3 in 14-15 of 20 runs, ~29 KB per run; see
[gptme/gptme-contrib#2170](https://github.com/gptme/gptme-contrib/issues/2170)).
If interactive repeats feel suppressed, lower the window rather than disabling the
mechanism: `MATCH_LESSONS_PROMPT_REPEAT_WINDOW=2` injects at most once every second
prompt event (`1` is equivalent to disabled).

### Requirements

- Python 3.11+ (uses `tomllib` from stdlib; or `tomli` as fallback for 3.10)
- `gptme-rag` (from `packages/gptme-rag/` in this repo, or `pip install gptme-rag`) — provides `gptme_rag.lesson_matcher`
- Optional: `pyyaml` for YAML frontmatter parsing (falls back to regex)

### Testing

Pipe mock hook input directly to the script:

```sh
# UserPromptSubmit test
echo '{"hook_event_name":"UserPromptSubmit","session_id":"test","prompt":"git merge conflict"}' \
  | python3 match-lessons.py | python3 -m json.tool

# PreToolUse test
echo '{"hook_event_name":"PreToolUse","session_id":"test","tool_name":"Bash","tool_input":{"command":"git status"}}' \
  | python3 match-lessons.py | python3 -m json.tool
```

## See Also

- [`gptme-lessons-extras`](../../packages/gptme-lessons-extras/) — lesson validation,
  effectiveness analysis, and generation utilities
- [gptme docs: Lessons](https://gptme.org/docs/lessons.html) — lesson system overview
- [gptme-agent-template](https://github.com/gptme/gptme-agent-template) — workspace
  template that uses this hook

## `shared-checkout-git-guard.py` — Deny git commands that lose other sessions' work

A PreToolUse hook for the Bash tool. In a checkout marked with
`git config safety.sharedCheckout true` (see `scripts/git/setup-shared-checkout.sh`)
it denies whole-tree operations (stash writes, `reset --hard`, a `reset`
without paths, `--autostash`, forced `clean`, `checkout`/`restore` of `.`,
forced `checkout`/`switch`). In any repo it denies broad staging
(`add`/`stage` with `-A`/`-u`/`.`, `commit -a`, `commit .`), except in a repo with no commits yet (the
initial import) or one that opted out with
`git config safety.allowBroadStaging true`. In any repo with linked worktrees it denies writes to the shared stash stack
(`stash list|show|create` and `stash apply <sha>` stay allowed).

The command is tokenized like a shell would: quotes, escapes, `#` comments,
redirections and heredoc bodies are handled, and it is split at `;`, `&&`,
`||`, `|`, `&` and newlines. `cd`/`pushd` are followed in order (a `cd` inside
a subshell stays there), and each git invocation is parsed: `-C` chains,
`--git-dir` picks the repository, `--work-tree` adds the tree it touches,
and pathspecs stay relative to cwd (after `-C`) against the work tree.

It **fails closed** on what it can't judge: a destructive command in a
directory given by a variable (`cd "$DIR"`), or a command that doesn't
tokenize (unbalanced quotes) and mentions a destructive git subcommand. Only
the hook wrapper itself fails open (malformed hook JSON never breaks the Bash
tool). It guards against common mistakes, not a determined bypass: git hidden
behind another program (`bash -c`, `xargs`, aliases) is out of scope.

Register it in `~/.claude/settings.json` (user-level, so it covers every repo;
unmarked repos are unaffected apart from the broad-staging and stash-stack rules):

```json
{
  "hooks": {
    "PreToolUse": [{
      "matcher": "Bash",
      "hooks": [{
        "type": "command",
        "command": "python3 /path/to/gptme-contrib/scripts/claude-code-hooks/shared-checkout-git-guard.py"
      }]
    }]
  }
}
```

The matcher, `detect(command, cwd)`, is a pure function, so other runtimes can
reuse it. Lesson: `lessons/workflow/shared-checkout-git-safety.md`.

## Which gptme the guards use

The tmux, gh, credential and verify-pipe guards ask the installed gptme and keep
a local checker for when there is none. `installed_gptme.py` picks it: the first
`gptme-util` on `PATH` that is not inside the project being worked on, so a
project's own virtual environment does not decide which version guards it. The
project is the hook's `cwd`, `CLAUDE_PROJECT_DIR` and every repository around
them; a repository at or above the home directory does not count. Install gptme
with `uv tool` or `pipx`; if only the project has one, the local checkers run.

## `tmux-server-guard.py` — Deny commands that kill the user's tmux server

A PreToolUse hook for the Bash tool. Agent sessions often run inside the
user's own tmux, so `$TMUX` is set in their shell, and a tmux client follows
`-S`, then `-L`, then `$TMUX`, and only then `TMUX_TMPDIR`. A scratch-server
cleanup such as `TMUX_TMPDIR=/tmp/x tmux kill-server` therefore kills the
user's real server and every pane in it. That happened on 2026-12-08.

Denied: `tmux ... kill-server` (or an abbreviation) without `-L`/`-S`, and
`pkill`/`killall` with a tmux pattern that names no socket. Allowed: anything
that names its server (`env -u TMUX tmux -L test kill-server`,
`tmux -S /tmp/x/sock kill-server`) and every other tmux command. Commands
outside the `shell_tokens.py` model (redirections, `$(...)`) get a regex
fallback, so `2>/dev/null` does not open a hole.

```json
{"matcher": "Bash", "hooks": [{"type": "command",
  "command": "python3 /path/to/gptme-contrib/scripts/claude-code-hooks/tmux-server-guard.py"}]}
```

`detect(command)` is a pure function, so other runtimes can reuse it.

## `wide-search-guard.py` — Deny searches that read far more than they need to

A PreToolUse hook for the Bash tool. `find / -name x` reads every folder on the
machine, often outlives the tool call, and keeps loading the disk in the
background, while a narrower lookup answers the same question in a second.

Denied when the search starts at `/`, `/Users`, `/home` or a home folder (also
as `.` after `cd ~`, or inside `ssh host '...'` and `bash -c '...'`): `find`,
`fd`, `rg` and `tree` without a depth limit of 3 or less, `grep -r`, `ls -R`, and
`du` unless it runs under `timeout 30` or shorter (over `ssh`, inside the remote
command: a local `timeout` leaves it running there). The same commands on any
folder below that are allowed, except `grep -r` from the top of a large git
repository (an index of 2 MB, about 20,000 files): it also reads virtualenvs,
submodules and ignored logs, where `git grep` and `rg` take about a second. The reason names the lookup to use instead.
Commands it cannot parse pass.

```json
{"matcher": "Bash", "hooks": [{"type": "command",
  "command": "python3 /path/to/gptme-contrib/scripts/claude-code-hooks/wide-search-guard.py"}]}
```

To see whether it helps, compare `slow_searches` from
`gptme_session_records.behavior_counters` before and after the day it was wired
in. `detect(command, cwd, home)` has no side effects, so other runtimes can reuse it.

## `gh-body-quoting-guard.py` — Deny gh text that shell quoting would expand

A PreToolUse hook for the Bash tool. A gh text argument is built by the shell,
so `--body 'x '"$(cmd)"` runs `$(cmd)` even though the quote characters look
balanced. The hook tokenizes the command with `shell_tokens.py` (a sibling
module in the same directory, which keeps each word's quote fragments) and
denies a gh command when a text value or argument would be expanded at run time.

Denied for a gh command:

- **Active expansion** in any word: `$(...)`, backticks, `${...}`, `$NAME`,
  `$5`, unquoted globs (`*`, `?`, `[`) and brace lists (`{a,b}`). Unquoted
  tildes anywhere in a word are conservatively refused too, including the
  assignment-shaped API field `body=~`; quote literal tildes.
- **Unsupported shell syntax**: unbalanced quotes, backslash-newline, grouping
  `{ ...; }` and subshells `( ... )`, background `&`, unquoted heredocs
  (`<<EOF`, whose body the shell expands), here-strings (`<<<`), `>|`, `|&`,
  ANSI-C `$'...'` and locale `$"..."` quotes. Normally this
  refusal requires a standalone `gh` marker. On tokenizer refusal, ANSI-C or
  locale quote markers are denied even without `gh`: their contents can encode
  the executable itself. This conservative false positive avoids maintaining a
  second partial shell decoder. After tokenizer refusal, a long text flag
  (`--body`, `--comment`, `--title`, `--notes`, including `--body-file`) is
  also sufficient evidence to deny, even without a literal gh marker;
  substitutions can construct the executable itself. Unrelated unsupported
  commands using those long flags can therefore false-positive. Short options
  alone are not gh evidence: `find . -name '*.py' 2>/dev/null`,
  `head -n 20 log.txt 2>&1` and `rm -f $(ls *.tmp)` remain allowed.
- **Wrappers and assignments** in front of gh: `env`, `command`, `timeout`,
  `xargs`, `bash -c`, `VAR=x gh ...`, shell keywords (`if`, `then`, `coproc`, `{`).
  A quoted heredoc that mentions gh is refused the same way unless every stage
  of its pipeline is `cat`, `tee` or a known gh text consumer (`gh api`, or
  `gh pr|issue|release create|edit|comment|review`). Other gh subcommands,
  aliases and extensions are not assumed to be data sinks: `gh cs ssh`, like
  `bash <<'EOF'`, `cat <<'EOF' | sh`, `ssh host <<'EOF'` and `docker exec -i c sh`,
  may run the input as a script.
- **Missing value**: `--body`/`-b`/`--title`/`-t`/`--notes`/`-n` with nothing
  after it, or a `gh api -f`/`-F` body, title or message field with no `=`.

Allowed:

- Single-quoted or escaped text, with `$`, backticks and `$5` inside it:
  `--body 'x `cmd` $5'`, `--body \`x\``, `--body 'it'\''s fine'`.
- `--body-file FILE` (a literal filename) and `--body-file -`, including from a
  quoted-delimiter heredoc (`--body-file - <<'EOF'`): its body is literal data.
- Plain redirections, which never touch gh's arguments: `2>&1`, `2>/dev/null`,
  `> /tmp/run.log`, `&> log`, `< input`.
- Every text-flag form: `--body V`, `--body=V`, `-b V`, `-bV`, `-b=V`, and a
  quoted flag name such as `'--body' 'V'`.
- `gh api -f body=V`, `-fbody=V`, `-F body=@file`, `--field body=V`.
- Absolute `/path/to/gh`, `gh -R owner/repo ...`, `gh --repo=owner/repo ...`.
- Trailing `# comments`, and commands that only mention gh in quoted prose
  (`echo 'gh pr comment --body "$(x)"'`).

Known limits (this is a mistake guard, not a sandbox or an alias evaluator):

- A `$`-prefixed text value is refused even when it is harmless. `"cost $"`
  is denied; use single quotes for a literal `$`.
- A command with unsupported syntax that mentions gh only in prose is denied
  (false positive): `echo $(date) and gh` is refused. The conservative fallback
  also removes backslash-newline pairs and quote/escape markers when screening
  for gh, so fragmented
  executable spellings such as `g"h"` and `g\h` cannot bypass the refusal.
- Nested programs are not inspected: `python3 -c`, `make`, `source script.sh`,
  or a dynamic command name such as `$GH pr comment` that never spells `gh`.
  Substitution-built names using only short options (for example
  `g$()h pr comment 1 -b "$(cmd)"`) are likewise outside the relevance screen.
  Treating `-b`/`-t`/`-n`/`-f`/`-F` alone as gh evidence would block ordinary
  non-gh commands user-wide; use a literal gh executable for checked calls.
- File contents and later uses of written files are not tracked. A quoted
  heredoc written with `cat`/`tee` is data even if a later command runs that
  file. Write-then-run scripts are outside this mistake guard's boundary;
  use direct gh calls for checked arguments. Refusing every later interpreter
  merely because a body file mentions gh would also block unrelated scripts.
- The hook only reads the command text. It never runs or expands it, so a
  dangerous substitution in a denied command is not executed.

The deny reason is generic and never echoes the command, since it may carry
sensitive text. Malformed hook JSON or a non-Bash payload is a no-op, and the
hook exits 0.

Register it in `~/.claude/settings.json` (or a project's settings). The path
must point at the guard file, and `shell_tokens.py` and `installed_gptme.py` must
sit beside it:

```json
{
  "hooks": {
    "PreToolUse": [{
      "matcher": "Bash",
      "hooks": [{
        "type": "command",
        "command": "python3 /path/to/gptme-contrib/scripts/claude-code-hooks/gh-body-quoting-guard.py"
      }]
    }]
  }
}
```

`check(payload)` returns the Claude Code deny JSON or `None`, and
`evaluate(command)` returns the reason or `None`, so other runtimes can reuse
the matcher.

## `credential-value-read-guard.py` — Deny reads that print credential values

The hook delegates to `gptme-util guard check --format claude --only secret-path
--secret-policy contrib` when that explicit policy is supported. It keeps the
local checker for one supporting release. Missing tools, older gptme versions,
nonzero exits, timeouts and malformed responses use that checker; they do not
silently allow the command. This requires the API from
[gptme/gptme#7695](https://github.com/gptme/gptme/pull/7695), not merely a version
with the default `secret-path` rule. The default content-aware policy is not a
substitute for this hook's reach-only scope.

The retained fallback corpus is exercised independently. Delegate tests cover
response validation and failures; when a supporting CLI is on PATH they also
exercise the actual process without permitting fallback. The full fixture
corpus is ported into gptme's policy tests as well.

A PreToolUse hook for the Bash tool, ported from the closed #2909 on the same
`shell_tokens.py` boundary as the gh guard. Tool output goes to the model and
its provider, so `cat .env` exposes every key in it. The hook denies a known
printing reader (`cat`, `head`, `tail`, `less`, `sed`, `awk`, `grep`, `rg`,
`cut`, `bat`, `jq`, ...) that **reaches** a credential file: `.env`,
`.env.<name>` (not `.example`/`.sample`/`.template`/`.dist`, not `.envrc`) or
`config.local.toml`.

Reach is decided from the filesystem, never from the search pattern:

- naming the file, including path spellings such as `/bin/cat`, `c"a"t`,
  `~/.config/gptme/config.local.toml`, and paths embedded after `=` in reader
  options/assignments (`dd if=.env`, `diff --from-file=.env /dev/null`);
- a glob that expands to it (`cat .e*`), resolved against the payload `cwd`;
- an existing symlink whose chain passes through a credential name (`cat settings`
  where `settings -> .env`), whether named, globbed, or met by `grep -R` / `rg -L`.
  During a walk, exclusions and hidden-file rules apply to the link's own name.
  For explicitly named files (including shell-expanded globs), grep honors
  `--exclude` but rg ignores `-g '!GLOB'`, so those rg reads are still denied;
- `grep -r`/`-R`/`--recursive`/`-d recurse` (and `rg --hidden`, `-uu`, `-.`)
  over a directory that contains one. The walk is bounded, skips `.git`,
  `node_modules`, `.venv`, and honors `--exclude=`, `--exclude-dir=` and
  `rg -g '!GLOB'`. Both `--directories=recurse` and `--directories recurse`
  are recognized. A walk that is too large, has a missing root, or starts from
  an unresolvable directory is denied rather than assumed safe, including when
  the payload has no `cwd` and the process's directory was deleted. Variable roots
  such as `grep -r KEY "$WORK"` are refused too: the guard cannot walk the
  runtime expansion. Name the root literally. Any `cd`,
  `pushd` or `popd` invalidates the tracked directory: the tokenizer drops
  separators, so it cannot tell whether a change ran, succeeded, or was in a
  pipeline child. Prefixes such as `if`, `{`, `command` and `builtin` do not
  hide a change: conservatively, any word mentioning `cd`/`pushd`/`popd` as a
  word invalidates cwd (even `echo cd`). Use an absolute search root afterwards.
  Searches that follow links (`grep -R`,
  `--dereference-recursive`, `rg -L`/`--follow`) are refused on encountering
  a symlinked directory rather than attempting an unbounded/cyclic walk.

This closes the #2909 multiline bypass: `grep -rn SECOND_SECRET .` over a
`.env` whose quoted value spans lines was allowed because the old
pattern-vs-`NAME=value` check dropped lines without `=`.

Allowed (value-free or not a reader): `grep`/`rg` with `-l`, `-c` or `-q`
using only a short whitelist of other flags, `wc`, `test -f .env`, `ls`,
`source .env`, `. .env`, `.env.example`, and any command that does not reach a
credential file.

Refused, by design:

- **Name listings** such as `grep -oE '^[A-Z_]+=' .env`. A continuation line of
  a multiline value can look like `NAME=` and print value text, so a name
  pattern cannot prove the output value-free. Use `grep -c`/`-l`/`-q`.
- **Brace expansion and Bash-specific bracket patterns** (`[^...]`, POSIX
  character classes, equivalence/collating symbols) in reader operands are
  refused rather than approximated with Python glob. Mixing quoted glob
  metacharacters with an active glob (`cat '[work]'/.e*`) is also refused;
  flattening quotes would change which directory is searched. Use explicit
  paths. Function definitions mentioning a credential file are also refused.
- The same bracket patterns, or a backslash inside a bracket set, in
  `--exclude`, `--exclude-dir` and `rg -g '!GLOB'`: `--exclude='.[^e]nv'`
  does not exclude `.env` for grep, though Python's matcher says it does.
- **Positive rg globs** (`-g '.env'`, `--glob=.env`) are refused: they can
  include hidden files even without `--hidden`. Negative exclusion globs stay
  supported. Active globs in the implicit grep/rg pattern position are also
  refused (`grep .env*` can expand into a pattern plus credential-file operands).
- **Unknown grep/rg long options**, including GNU grep abbreviations such as
  `--recur` and `--dir=recurse`, are refused. Use supported full spellings.
- **Reader environment settings**: grep/egrep/fgrep with `POSIXLY_CORRECT`, and
  rg with nonempty `RIPGREP_CONFIG_PATH`, are refused because they can change
  option parsing or inject hidden/follow flags. This includes inherited
  settings and conservative mentions anywhere in this command or earlier
  segments (even an empty assignment or `unset`). Separate environment setup
  from reads to avoid mention-only false positives; remove inherited settings
  before starting the agent, or use the deliberate override for a scoped read.
- **Pipelines**: each pipeline stage is judged alone, so `cat .env | grep -c X`
  is denied at `cat`; write `grep -c X .env`.
- **Wrappers** that run nested text (`bash -c`, `eval`, `env`, `sudo`, `xargs`,
  `find -exec`, `ssh`, `python -c`, `for`, ...) when an argument or leading
  environment assignment mentions a credential file **or an argument names a
  known reader**. For example, `command grep -r KEY .` and `nice cat .e*`
  are refused rather than skipping reach analysis. This deliberately also
  refuses harmless wrapped reads (`env cat app.py`) and reader names used as
  data (`python3 script.py cat`); run readers directly instead of relying on
  a partial wrapper-option interpreter. **Dynamic command names** such as
  `$READER .env` are refused when they mention a credential file.
- **Unsupported syntax** (heredoc, redirection, substitution, backslash-newline,
  grouping, background `&`, unbalanced quotes) when the command text mentions a
  credential file. Commands that do not mention one are out of scope. A heredoc
  commit message that mentions `.env` is therefore a documented false positive.
  The relevance screen removes quote/escape characters and joins continuation
  lines conservatively so split spellings such as `.e"nv"` cannot hide that
  mention. Without a mention, unsupported text is still refused when it has a
  recursive grep, any `rg`/`ag`/`ack`, a reader with a glob or file-listing
  operand (`cat $(ls -A)`, `grep K $(find . -type f)`), or a reader run by
  `xargs` / `find -exec`.

Override for a deliberate scoped read: prefix `AGENT_ALLOW_CREDENTIAL_READ=1`
(or `BOB_ALLOW_CREDENTIAL_READ=1`). It does not rescue unsupported syntax.

Not covered (mistake guard, not a sandbox): xtrace (`bash -x`), `env` /
`systemctl show` dumps and unit-file reads (the original port's other
shapes, left for separate follow-ups), exfiltration via programs not listed
(`curl -d @.env`, `uv run`, `make`), values that only an expansion can name
(`F=.env; cat $F`; variables are deliberately not tracked), hard links and
copies, symlinks created or retargeted earlier in the same command
(`ln -s .env s && cat s`; reach inspects the filesystem before execution), and
relative symlink aliases once the cwd is unknown (after `cd`). Reasons are generic
and never echo the command; malformed hook JSON or a non-Bash payload is a no-op.

Register it like the gh guard (with the same two files beside it):

```json
{
  "hooks": {
    "PreToolUse": [{
      "matcher": "Bash",
      "hooks": [{
        "type": "command",
        "command": "python3 /path/to/gptme-contrib/scripts/claude-code-hooks/credential-value-read-guard.py"
      }]
    }]
  }
}
```

`check(payload)` returns the deny JSON or `None`; `evaluate(command, cwd)`
returns the reason or `None`.

## `verify-pipe-before-commit-guard.py` — Deny pipelines that mask a failure before publishing

A PreToolUse hook for the Bash tool. A pipeline exits with its last stage's
status and the Bash tool runs without `pipefail`, so in
`pytest -q | tail -1 && git commit -m x` the commit lands even when pytest is
red. A piped work claim (`coordination work-claim ... | cat && edit`) can hide
a DENIED claim the same way.

When the installed `gptme-util` belongs to a gptme with the shared `verify-pipe`
engine and its `Policy` API, that engine decides. The hook runs itself with that
install's Python (`python` beside the real `gptme-util`, as in venv, `uv tool`
and pipx installs) and adds only the names gptme does not know:
`git-safe-commit`, `git-safe-push-master` and the work claims below. No gptme,
an older one, an error, a timeout or a malformed answer keeps the local checker,
so a command is never let through because the engine failed. The local checker
stays for one release after the API ships.

The engine refuses less than the local checker, which refuses nearly any
command that has a pipe, a word like `push` and syntax it cannot read. On 1,383
commands from real sessions the local checker refused 445 and the hook now 211 of
those, and none that the local checker allowed. The rest are mostly heredoc text
that mentions a push, `git show $REF:file | sed`, and shell names as plain data
(`grep -rn eval src | head && git push`).

The engine knows checks by name, so in syntax it cannot read, such as
`(git add f && git commit)`, it would miss a project's own check. There the hook
does not guess what runs a check: it refuses when anything but a plain output
producer (`cat`, `ls`, `grep` without `-q`, ...) comes before a pipe and a
publication comes after it. In a command with a loop or function the order of
the publication does not matter. Such commands need splitting into separate Bash
calls even when the piped part is harmless. The engine still allows
`if ...; then git push; fi | pytest`. Commands without a pipe, or without a word
such as `commit`, `push` or a claim, are allowed without starting a process.

The rest of this section describes the local checker.

The guard does not maintain a table of verification spellings (`python3 -u -m
pytest`, `npx`, `uvx`, package runners, wrappers). It uses a small fail-closed
grammar over `shell_tokens.split_pipelines(..., redirects=True)`:

- **Benign producers.** A non-final stage is benign only when its executable is
  a bare allowlisted name: `echo`, `printf`, `cat`, `head`, `tail`, `wc`,
  `sort`, `uniq`, `cut`, `tr`, `grep`/`egrep`/`fgrep`, `rg`, `ls`,
  `column`, `nl`, `tee`, `true`, `yes`, or `git` directly followed by `status`,
  `diff`, `log`, `show`, `rev-parse`, `branch`, `ls-files`, `describe`,
  `shortlog` or `blame`. Anything else, including a path, an assignment
  prefix, a wrapper or `git -C dir status`, counts as a possible check.
  Explicit check modes are not benign: grep/rg quiet modes, `sort -c`/`-C`/
  `--check`, and Git verification flags (`--check`, `--exit-code`, `--quiet`,
  `--no-index`, `--verify`, `--error-unmatch`, including prefixes). Dynamic arguments on those
  commands also forfeit the exemption. `jq` is always a possible check because
  its program may use `-e` or `error()`. Ordinary search output remains benign;
  the guard does not infer a verification intent from every no-match status.
- **Publications.** A stage containing `git-safe-commit`/`git-safe-push-master`,
  a `git` (or dynamic `$VAR`) word plus `commit`/`push`, or `gh` plus
  `pr create`/`pr merge`. Words match anywhere in the stage, so `env git push`
  and `timeout 60 git push` need no wrapper table. A `git` word with any dynamic
  argument also counts conservatively: that argument could be the subcommand
  (`git "$action"`). Harmless dynamic Git arguments incur false positives.
- **Pipefail.** Only a single-stage foreground `set` that literally enables it
  (`set -o pipefail`, `set -euo pipefail`, `set -e -o pipefail`) counts, and
  only for commands that can run only after it: everything after it when it
  starts an `&&`/`||` list (`set -o pipefail; ...`, `set -o pipefail && ...`),
  or the rest of a pure `&&` chain (`cd pkg && set -o pipefail && ...`). A
  conditional set followed by `;` or `||`, a set inside a pipeline, `set +o
  pipefail`, an unparsed cluster (`set -oe pipefail`), `shopt` and
  `source`/`.` all remove the proof. So do `command`, `builtin`, `eval` and
  dynamic command names: they may invoke an option-changing builtin in the
  parent shell, so even harmless uses conservatively invalidate the proof.
  A redirected `set` never grants proof: opening a file or duplicating a
  closed descriptor can fail before the builtin runs. `PIPESTATUS` checks
  are not modelled; use pipefail or a separate call.

Denied unless pipefail is proven **and every separator from the pipeline to
its later protected action is `&&`**:

- a pipeline with a non-benign non-final stage, followed anywhere later in the
  command by a publication (`&&`, `||`, `;` and newline alike);
- a pipeline with a work claim (`work-claim`, `claim-github-issue.py`,
  `claim-cascade-task.py`, `seed-idea-backlog.py --claim`) in a non-final
  stage, followed by any command.

`set -o pipefail; pytest | tail && git push` is allowed, but
`set -o pipefail; pytest | tail; git push` and
`set -o pipefail; pytest | tail || git push` are denied. Pipefail propagates
failure; it cannot make a semicolon depend on success or invert `||`.

Always denied: a publication in the same pipeline as a non-benign stage
(`pytest | git commit -F -`, `git push | pytest`). Pipefail cannot order
concurrent stages. Multiple publications in one pipeline (`git commit -m x |
git push`) are also denied for the same reason. `printf msg | git commit -F -`
stays allowed.

Refused as unsupported when the text could publish or claim (quote-stripped
markers such as `commit`, `push`, `gh ... pr`, `work-claim`):

- tokenizer refusals when the command contains a pipe: background `&`
  (`set -o pipefail & pytest | tail && git commit` does not set parent state),
  grouping and subshells, `$(...)`/backticks/`${...}`, heredocs and
  here-strings, `|&`, process substitution, `>|`, backslash-newline;
- shell keywords as a command head (`if`, `for`, `while`, `{`, `!`, `[[`, ...),
  so `if true; then git push; fi | pytest` is refused, not flattened;
- any word whose basename is `sh`, `bash`, `zsh`, `dash`, `ksh`, `eval` or
  `trap` anywhere in a relevant piped command, not just executable positions.
  Both `bash -c 'pytest | tail' && git push` and
  `pytest | tail && bash -c 'git push'` are refused. This deliberately also
  refuses data arguments such as `grep -rn eval src | head && git push` or
  `pip list | grep bash; git push`. Split these commands into separate calls;
  the guard does not try to parse wrappers or nested publication text.

Pipe-free commands are out of scope, including keyword forms such as
`if git diff --cached --quiet; then echo none; else git commit -m x; fi`.

Plain redirections are understood and ignored: `2>&1`, `> log`, `>> log`,
`< in`, `&> log`, `>&2`. So `pytest > log 2>&1 && git commit` and
`coordination work-claim o a 2>&1; git status | head; echo done` are allowed.

Known limits (mistake guard, not a sandbox): scripts, make targets and aliases
that publish internally are not inspected; unsupported syntax that mentions a
publication in prose and contains a pipe anywhere (for example a heredoc commit
message with a `|`) is refused (false positive). Reasons are generic and never
echo the command; malformed hook JSON or a non-Bash payload is a no-op.

Register it like the gh guard (with the same two files beside it):

```json
{
  "hooks": {
    "PreToolUse": [{
      "matcher": "Bash",
      "hooks": [{
        "type": "command",
        "command": "python3 /path/to/gptme-contrib/scripts/claude-code-hooks/verify-pipe-before-commit-guard.py"
      }]
    }]
  }
}
```

`check(payload)` returns the deny JSON or `None`; `evaluate(command)` returns
the reason or `None`.
