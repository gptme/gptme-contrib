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

The tmux, gh and verify-pipe guards ask the installed gptme and keep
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

A standalone Bash PreToolUse checker for commands that print credential values
into the conversation. It uses the content-aware print policy and does not call
an installed gptme. The removed `--secret-policy contrib` adapter depended on an
unreleased policy; its port was closed in
[gptme/gptme#7695](https://github.com/gptme/gptme/pull/7695).

A bounded replay over 3,000 saved command/cwd pairs refused 5 (0.17%) with
this checker, compared with 725 (24.2%) using the former strict evaluator on
the same sample. No replay command executed; both evaluators completed with
zero errors and no missing-cwd fallbacks. These are sample refusal counts,
not a population-wide false-positive rate. Synthetic direct-read protection
and supported loading/count/name behavior are tested separately.

The checker recognizes ordinary printing readers, including `cat`, `head`,
`tail`, `sed`, `awk`, `grep`, `rg`, `jq` and `yq`, against `.env`, `.env.<name>`
and `config.local.toml`. Example/sample/template/dist files and `.envrc` remain
ordinary files. Reader command words are normalized with `shlex`, including
absolute executable paths and quoted spelling. `find` with a literal credential
name selector and a printing `-exec`/`-execdir` reader is checked too.

It preserves supported value-free work: loading with `source`/`.`, presence
checks, `grep`/`rg` names/counts/quiet modes, anchored name-only patterns,
names-only `cut -d= -f1 .env` and `sed 's/=.*//' .env`, reducing pipelines and
captured reads. A pattern mentioning a credential name
while searching an ordinary source file is data, not a credential read.
When the file being read holds a quoted value that spans lines, such as a
private key, only counts, file names and quiet modes stay allowed: `cut`, `sed`
and name patterns would print the later lines.
Quoted prose and quoted heredoc file contents are data. Literal command
substitutions, whatever the outer command is, and expansions in unquoted heredocs,
are inspected with bounded nesting. The outer command may print its arguments (a
verbose `curl`, a diagnostic from `export`), so `export $(cat .env)` and
`docker run -e T=$(cat .env)` are refused; a captured assignment
(`T=$(cat .env)`) and a quoted `-n`/`-z` presence test stay allowed. Commands that share a line with a heredoc
are still checked, and a heredoc fed to a shell is checked as commands. A capture
exempts only the assignment: in `X=$(pwd) cat .env` the read is still printed.

For recursive `rg`, each path is judged by ripgrep's own order: a `-g`/`--iglob`
glob first, then hidden, ignored and type rules. Git is asked whether a path is
ignored. `core.excludesFile` is taken from the global git config only, which is
the file ripgrep reads, or `git/ignore` in the user's config folder when it is not
set; a repository-local value does not count, nor does `core.ignoreCase`. Other
repository-local git settings still apply (`core.worktree`, which ripgrep does not
read, can point git at a different `.gitignore`). `.ignore`,
`.rgignore` and ripgrep's config file are not modelled. This is a guard against
mistakes, not against someone who wants to get around it.

Globs are resolved against possible cwd contexts, retaining the starting
directory and resolvable visited targets when shell transitions are uncertain. Recursive grep discovery checks
credential files in the search root and one child level; it does not maintain
a host-specific path index or walk the entire workspace. A discovered credential
file matters only when the search pattern could print a value line, including
quoted multiline continuations. Ordinary unrelated searches remain usable.
A glob that expands to folders is searched the same way, up to 500 folders.

Redirects are not read as file arguments. The text of `bash -c '...'` or
`sh -c "..."` is judged like any other command. Plain values of `F=.env`,
`export F=.env` and `for f in .env*` are followed to the command that uses them.
A command is judged as written first; the look with values filled in and globs
followed to folders can only add a refusal. A symlink is a read when its target
is a credential file, including a chain (`settings` → `.env`) and the file
named by `dd if=` or `diff --from-file`. A pipe inside `$(...)` or backticks
belongs to that command.

Not covered: brace expansion (`cat .e{nv,x}`), `while read ... < .env`,
`$(<.env)`, `mapfile`, `xargs cat` after `ls` or `find`, `eval`, Python and other
programs, `cp .env /dev/stdout`, printing a variable after sourcing, and a
variable that is unset, is set from `$(...)`, from another variable or in an earlier
call, or is used inside a single-quoted `bash -c`.

This bounded mistake guard does not interpret arbitrary nested programs, shell
expansions, reader-specific configuration or every filesystem alias.

Generic xtrace and environment-value dumps are refused. Names/count reductions,
program launches through `env`, named `printenv` variables and shell setup
commands stay allowed. Refusal reasons suggest a safe alternative and never
include command text or file contents. Malformed payloads remain no-ops.

A deliberate scoped read can prefix `AGENT_ALLOW_CREDENTIAL_READ=1`. A deliberate
trace of a secret-free command can use `AGENT_ALLOW_XTRACE=1`.
An override applies only to its own command, not to a later one or to another
stage of the same pipeline.

### Disposition of the former strict corpus

The previous corpus remains in git history and on the preserved core policy
branch. This is an intentional policy replacement; strict parity is no longer
the acceptance criterion. The migrated suite retains ordinary named reads,
credential suffixes, glob/matching-recursion cases, source/name/count controls,
prose/heredoc controls, payload handling, safe reasons and standalone replay.

| Former test family | Replacement disposition |
|--------------------|-------------------------|
| Named credential-value readers | Retained, with a reader/filename fixture matrix |
| Source, counts, quiet and ordinary-file controls | Retained, including the complete former `ALLOWED_NAMED` list |
| Name patterns, reducing pipelines, captures | Allowed by the print policy; explicit positive controls replace strict refusals |
| Recursive or glob search | Content-aware, shallow discovery; matching and unrelated-pattern controls retained |
| Blanket wrapper/syntax refusal, missing roots, strict walk budgets | Retired with the strict parser; ordinary wrapped/prose searches have permit controls |
| Parser internals, shell aliases and reader-environment modeling | Retired with the strict implementation. A symlink to a credential file is still a read |
| Delegate validation/fallback and installed-policy tests | Replaced by a no-external-process test; the delegate was removed |
| JSON payloads, `evaluate`/`check`/`main`, process agreement | Retained |

Register the standalone file:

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

`check(payload)` returns deny JSON or `None`; `evaluate(command, cwd)` returns
the reason or `None`. Tests inspect command strings without executing them and
use synthetic credential-file fixtures.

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
