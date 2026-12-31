# gptme-agent-events

A live, harness-agnostic event stream of what an agent is doing (tool calls,
test runs, commits, pushes, PRs, errors, turn ends), plus sinks that consume it.
The first sink is **sound**: hear an agent work, using gptme's own sound effects.

**Status:** alpha (`0.1.0`). Claude Code, gptme and Codex are supported and
tested against real trajectories.

## Why

Every agent harness already writes a trajectory log as it works. This package
follows those logs on the agent's host and turns new lines into one small
schema, so anything downstream (a sound player, a status widget, a dashboard)
can ask "what is the agent doing right now?" without knowing each harness's
log format, and without adding hooks to the agent's hot path.

## Install

Not published on PyPI. From a gptme-contrib checkout:

```bash
uv run --package gptme-agent-events gptme-agent-events --help
# or install the command
uv tool install "git+https://github.com/gptme/gptme-contrib#subdirectory=packages/gptme-agent-events"
```

It depends on [gptme-sessions](../gptme-sessions/README.md), which provides the
shell parser for detecting commits and pushes. The sound sink needs gptme
installed (for its sound files) and a system player (`afplay`, `paplay` or
`ffplay`).

## Usage

```bash
# On the agent's host: follow every live trajectory, one JSON event per line.
gptme-agent-events tail --agent bob

# Hear it from your own machine.
ssh bob 'gptme-agent-events tail --agent bob' | gptme-agent-events sound

# The whole fleet, with Alice and Gordon a bit quieter.
{ ssh bob    'gptme-agent-events tail --agent bob'    &
  ssh alice  'gptme-agent-events tail --agent alice'  &
  ssh gordon 'gptme-agent-events tail --agent gordon' & } \
  | gptme-agent-events sound --agent-volume alice=0.6 --agent-volume gordon=0.6

# Your own local sessions.
gptme-agent-events tail | gptme-agent-events sound
```

Useful `tail` options:

- `--root HARNESS=DIR` adds or replaces a trajectory root, for agents that keep
  logs outside the defaults (for example `--root gptme=~/bob/logs`).
- `--harness` limits which harnesses are followed.
- `--from-start --once` replays recently active files and exits, which is
  handy for checking what the extractors make of a session.

Default roots: `~/.claude/projects` (or `$CLAUDE_CONFIG_DIR/projects`),
`$GPTME_LOGS_HOME` or `~/.local/share/gptme/logs`, and `~/.codex/sessions` (or
`$CODEX_HOME/sessions`).

## Event schema

```json
{"kind":"tool","ts":"2026-11-12T10:20:34.334Z","agent":"bob","harness":"claude-code",
 "session":"e68fc377-…","tool":"Bash","tool_class":"test"}
```

| Field | Meaning |
|-------|---------|
| `kind` | `tool`, `turn_end`, `error`, `commit`, `push`, `pr_open`, `session_start` |
| `tool` | The harness's own tool name (`Bash`, `patch`, `exec_command`, …) |
| `tool_class` | Harness-agnostic class: `read`, `search`, `write`, `shell`, `test`, `web`, `agent`, `other` |
| `subagent` | `true` for work done by a subagent of the session |
| `detail` | `cwd` (private) and `repo` (GitHub `owner/name`) where known; `path` (private) for file writes; `sha`, `url`, `ref`, `dir` (private) and `source` (`git` or shell) for commits, pushes and PRs |

The follower keeps append offsets and buffers partial lines until their newline.
`gptme-sessions` decodes each complete line and selected Codex identity headers
from those bytes, without re-reading the file. Records must be UTF-8 JSON
objects without a BOM and with finite numbers. Malformed or undecodable lines
are skipped individually, so they do not discard valid neighboring events.
The event extractors still interpret tools; the follower still owns delivery and
file replacement handling.

### Commits and pushes come from git

Shell output is a weak signal for whether a commit landed: wrapper scripts,
hooks and `| tail` hide the `[branch sha]` line, unattended scripts commit
without any tool call, and a commit can be undone a second later. So `tail`
also watches git's reflogs for every repository an agent touches (any event's
cwd or commit directory, plus `--repo DIR`):

- `logs/HEAD` and `worktrees/*/logs/HEAD` entries starting with `commit` become
  `commit` events;
- `update by push` entries under `logs/refs/remotes/` become `push` events.

Full rediscovery also checks a bounded tail of old, untracked remote reflogs:
filesystem mtimes can lag the event timestamps. Recent pushes are recovered even
without a saved offset; genuinely historical logs do not acquire retained
cursors. This adds cold-tail I/O on full sweeps, not on ordinary hot polls.
If both a log's cursor and replay guard have been discarded (for example after
removal), recovery may replay earlier pushes within the registration window;
subsequent sweeps do not replay them again.

Commits are attributed to sessions through their `Git-Session-Id` trailer, and a
push through the trailer of the commit it pushed. When the trailer names a
session the follower has seen, the event takes that session's harness;
otherwise `harness` is `git` (for example, a script commit). For watched
repositories, shell results annotate matching reflog events rather than producing
a second event. A missing trailer can inherit the shell result's session,
harness and tool: commits match by SHA when available, otherwise a unique result
of the same kind in the same repository within five seconds is required. A
trailer always wins over shell attribution. Events may wait up to five seconds
for a tool result from the next poll; unmatched shell evidence is emitted as a
fallback (including repositories with reflogs disabled), except where it adds
nothing: a commit result without a hash is dropped when the checkout has a HEAD
reflog, because the reflog either reported that commit already or shows that
none was made (a refusal hidden by `| tail`). This can lose a real quiet commit
when its result first reveals the checkout more than two minutes after the
commit: that entry predates the watcher's registration window. Ambiguous concurrent
results are not used to guess a session. Pass `--no-git` to rely on shell output
only. Deduplication also has a bounded ordering window: if a quiet push result
is emitted after the five-second wait and its reflog is discovered only later,
the push can be reported twice. Without a printed SHA, that earlier shell result
has no durable identity with which to suppress a later reflog event safely.

Without git watching, or for repos that can't be resolved, commits, pushes and
PRs are reported when the tool **result** shows the command succeeded; a failed
call becomes `error` instead. A dry run, `--help` or text that only mentions a command
does not count. A command that is still running in the background reports
nothing when the harness's background notice is recognized; with git watching,
its commit or push arrives through the reflog. Claude Code's text-only background
notice is recognized at the start of the result, not after arbitrary command
output (which could itself quote a notice). A notice appended after earlier output
can therefore be mistaken for completion. PRs always come from the tool result (`gh pr
create` output). A PR URL is attached only when that output can be attributed to
creation: a lookup elsewhere in a compound command may print an existing PR's
URL, even if it is the only URL. Ambiguous commands can still emit an unlinked
`pr_open`; success of the whole shell command does not prove that every step
succeeded. gptme's markdown tool format has no call ids, so there they are
reported with the call.

Codex results decode structured exit codes and stdout inside `exec` text blocks,
including legacy shell metadata. A nonzero result is an error, not a landing;
a running cell or process remains unknown even if another result succeeded.
Per-call `workdir` controls commit attribution without changing the session cwd.
Cells with mixed or partially specified workdirs suppress shell landings rather
than attributing a different checkout's commit to the session repository; errors
are still reported, and reflogs remain authoritative for actual landings.
This does not track continuation handles: later polls do not inherit the original
command, and actual commits/pushes can still arrive through git's reflogs.

### Privacy

Events never contain prompts, replies, shell commands or tool output. Commands
are inspected in memory to classify them and then dropped. The stream is meant
to stay private (stdout, ssh). Any sink that publishes beyond the agent's own
host must drop `detail.cwd`, `detail.dir` and `detail.path`, and only forward
`repo`/`sha`/`url`/`ref` for public repos. Commit slugs come from the checkout's
`origin`, parsed with an exact GitHub host and scheme-default port. Pushes
remain unlinked: reflogs record the remote name, not the URL used at push time,
so even a currently public remote cannot authorize historical push details.
Shell-only pushes also do not carry an authorized repo, and landings never
inherit the session cwd's repo. Push events still reach private sinks such as
sound; they do not replace the public feed's latest authorized milestone.

## Sounds

`sound` prints one line per event (local time, agent, harness, session,
event kind, tool, repo@sha or URL, then `♪ sound` or why it was skipped:
`throttled`, `busy`, `silent`), so the terminal doubles as a live log; `-q`
turns that off.

```
11:48:48 bob      claude-code 9e91d4cc tool:shell     Bash                                     ♪ seashell_click
11:48:49 bob      claude-code 9e91d4cc commit         Bash ErikBjare/bob@d6e437d98e80 (git)     ♪ chime_clean_ring
```

`gptme-agent-events sound --list` shows the mapping. Defaults use the sounds
gptme ships with:

| Event | Sound |
|-------|-------|
| `turn_end` | `bell` (gptme's ding) |
| `tool` read / search / web | `page_turn` |
| `tool` write | `file_write` |
| `tool` shell | `seashell_click` |
| `tool` test | `drilling` |
| `tool` agent | `dispatch` |
| `tool` other | `sawing` |
| `commit` / `push` / `pr_open` | `chime_clean_ring` / `chime_complex_ring` / `chime_improved` |
| `error` | `error` |
| `session_start` | `chime` |

Older sound directories can supply `sawing` when `dispatch` is missing and
`chime_beating` when `error` is missing. Both `--list` and `--dry-run` show the
selected names. An explicit `--map` always wins, including an empty value to
silence an event, as in `--map tool:read=`.

Tool sounds are throttled during bursts (`--min-gap`, default 0.15 s);
milestones are never dropped for spacing.

## Publishing a public status feed

`publish` keeps one row per agent up to date in gptme.ai's `agent_status`
table (the "what are the agents doing" feed). Only public-safe facts leave the
host:

- `state` (working/idle) and the latest `activity` class, never task text,
  commands, paths or output;
- the latest commit, push or PR **only if its repository is public on
  GitHub** (checked via the GitHub API; unknown counts as private). Negative
  lookups are cached (failed ones, such as a rate limit or a network error, for
  a minute only), but positive visibility is rechecked for new milestones
  and before writing retained milestone details. A revoked or failed lookup
  clears the retained details within one heartbeat interval, even when the
  agent is idle and its row has stopped changing. The retained milestone is
  the most recent *public* landing: a landing in a private repository never
  replaces it, so its `milestone_at` stays the timestamp of that public event;
- commits elsewhere only as a count over the last hour.

Milestones are written at once; other changes at most every 20 s per agent,
plus a heartbeat every 4 min while working. Retained milestone details are
reauthorized on that same 4 min cadence regardless of state, so a repository
that turns private is stopped from being served even if nothing else changes. After 5 quiet minutes the agent is
published as idle. Failed writes retain the latest pending row and retry no
faster than the write interval (at least one second), even for milestones.
Failures report only HTTP status or exception class on stderr, never credentials
or token-command output. End-of-input flushes debounced changes once; it does
not override failed-write backoff or wait for recovery.

```bash
# One host publishing for several agents, pulling their streams over ssh:
{ gptme-agent-events tail --agent bob &
  ssh alice@alice '~/.local/bin/gptme-agent-events tail --agent alice --no-git' &
  ssh gordon '~/.local/bin/gptme-agent-events tail --agent gordon --no-git' & } \
  | gptme-agent-events publish --agent bob --agent alice --agent gordon \
      --supabase-url "$GPTME_FEED_SUPABASE_URL" --anon-key "$GPTME_FEED_ANON_KEY" \
      --token-cmd "my-gptme-ai-token"

# See what would be written:
gptme-agent-events tail | gptme-agent-events publish --agent bob --dry-run
```

A commit is published only if its SHA is in the checkout it was reported from.
The publisher looks at that path on its own host. If a peer's path also exists
there without that commit, or git may not open it, the commit is only counted,
not linked.

`--token-cmd` prints an access token for the account that owns the agents in
`public_agents`; it is re-run when the token expires. `GITHUB_TOKEN`, if set,
raises the GitHub API rate limit for visibility lookups.

## Library use

```python
from gptme_agent_events import Follower, default_sources

for event in Follower(default_sources(), agent="bob").run():
    print(event.kind, event.tool_class)
```

Extractors can also be fed records directly
(`ClaudeCodeExtractor(session).feed(record)`), which is how other sinks or
publishers can reuse the parsing without the follower.

## Roadmap

- Publisher for a public status feed (replacing the single-row
  `bob_heartbeat` beacon behind gptme.ai's "Right now Bob is" widget), with a
  privacy projection that only names things already public.
- Copilot and Pi extractors (gptme-sessions already parses both).
