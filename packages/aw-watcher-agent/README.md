# aw-watcher-agent

An [ActivityWatch](https://activitywatch.net) watcher for **AI coding
assistants** (gptme, Claude Code, Codex). It logs agent sessions and per-tool
activity to your **local** aw-server, so AI work shows up in the aw-webui
Timeline alongside window/AFK data instead of looking like idle time.

**Status:** alpha (`0.2.0`). Session tracking and the Codex log-tailer work and
are dogfooded against a local aw-server, as is the Claude Code log-tailer. gptme
ships an opt-in hook for session and per-tool events (set
`GPTME_AW_WATCHER_AGENT=1`). An aw-webui "AI work" view is not built yet.

This is the controller use case behind
[ActivityWatch/activitywatch#1215](https://github.com/ActivityWatch/activitywatch/issues/1215).

## Design

- **Local-only, privacy-first.** Writes go only to your own aw-server
  (default `http://127.0.0.1:5600`). No hosted aggregation and no transcripts —
  only coarse metadata (harness, model, category, tool name, status, counts).
- **No dependencies.** A small vendored stdlib REST client instead of
  `aw-client` / `aw-core`, so it is light enough to call from a lifecycle hook.
- **One clean Timeline block per session.** `emit-start` posts a zero-duration
  placeholder; `emit-end` deletes it and posts a single event with the full
  duration plus `outcome`. If the session crashes before `emit-end`, the
  placeholder still marks that it started.
- **Never breaks the session it observes.** Errors are reported on stderr and
  the CLI exits 0, unless you pass `--strict`.

## Install

```bash
pipx install aw-watcher-agent   # or: pip install aw-watcher-agent / uv tool install aw-watcher-agent
# latest unreleased master:
uv tool install "git+https://github.com/gptme/gptme-contrib#subdirectory=packages/aw-watcher-agent"
# or, from a gptme-contrib checkout:
uv pip install -e packages/aw-watcher-agent
```

On master, aw-watcher-agent depends on `gptme-sessions`, which is not on PyPI
yet. uv takes it from the same repository, but plain `pip` looks for it on
PyPI and fails with "No matching distribution found for gptme-sessions". To
use pip, name both packages in one command:

```bash
pip install \
  "gptme-sessions @ git+https://github.com/gptme/gptme-contrib#subdirectory=packages/gptme-sessions" \
  "git+https://github.com/gptme/gptme-contrib#subdirectory=packages/aw-watcher-agent"
```

This installs the `aw-watcher-agent` command. You need a running aw-server
(ActivityWatch's default on port 5600).

## Usage

### Sessions

```bash
# Create the session bucket (idempotent; emit-start also does this)
aw-watcher-agent ensure-bucket

# At session start
aw-watcher-agent emit-start \
  --harness claude-code --model claude-opus-4-7 \
  --category code --session-id 8531 --trigger autonomous --workspace myagent

# At session end (reads the saved start state, records duration + outcome)
aw-watcher-agent emit-end --session-id 8531 --outcome productive
```

Events land in the bucket `aw-watcher-agent_<hostname>` (type
`app.agent.session`), which appears in aw-webui automatically.

Session flags (shared by `emit-start`, `emit-end` and `emit-activity`):
`--harness`, `--model`, `--category`, `--session-id`, `--trigger`,
`--workspace`, `--hostname` (default: the machine hostname) and `--server`
(aw-server base URL). `emit-end` additionally takes `--outcome` and
`--duration` (seconds; used only when no start state was recorded). Values
passed to `emit-end` override the ones saved at start.

Start state is kept per session id under
`$XDG_STATE_HOME/aw-watcher-agent/` (default `~/.local/state/aw-watcher-agent/`).

### Claude Code without hooks (log-tailer)

`tail-claude-code` reads the transcripts Claude Code already writes under
`~/.claude/projects/` (or `$CLAUDE_CONFIG_DIR/projects`) and posts one
session event per working block, so Claude Code work shows up on the Timeline
with no harness configuration:

```bash
aw-watcher-agent tail-claude-code            # every transcript
aw-watcher-agent tail-claude-code --gap 600  # split blocks on 10 min idle
```

Only `timestamp`, `sessionId`, `uuid` and `cwd` are read; prompts, replies and tool
payloads are never touched. A session is split into blocks on idle gaps
longer than `--gap` (default 15 min), so a session left open overnight is not
counted as agent time. The trailing block is held back until it has been idle
for `--gap`, and a per-transcript cursor records each successful post. A scan
that starts while another one is running is skipped, and `--file` skips a transcript
that is already being processed. Cursor writes are atomic; retrying a failed later post does not replay the checkpointed prefix. Once blocks
have been emitted, changing `--gap` for that transcript is rejected rather than
posting overlapping representations. A digest of the checkpointed event metadata
also rejects historical inserts, rewrites or truncation that change already emitted
blocks; it does not silently skip or replay them. Only a missing cursor starts a
new import: unreadable, corrupt or older count-only cursors fail closed. Preserve
such a cursor and reconcile the destination events before resetting it, since
removing it reimports the transcript. A failed transcript is reported on stderr
without preventing other transcripts from being processed. A server connection
failure stops the scan immediately with one message naming the server and how to
retry. A truncated response from a reachable server is a per-transcript error,
so the Claude Code scan continues. Confirmed posts remain checkpointed. If a
successful response body is unreadable, a write may already have been accepted;
its checkpoint is not advanced and retry may duplicate that write.
`--strict` returns nonzero on either
kind of failure; the default exit status remains zero for lifecycle hooks.
This is not transactional exactly-once
delivery: a crash after the server accepts a post but before its checkpoint can
still duplicate that last event on retry. Events land in the same session bucket
as the hooks below, with `harness=claude-code` and `workspace` set to the project
directory. Use either the tailer or lifecycle hooks for a session, not both.

A resumed Claude Code session writes a new transcript that begins with copies of the
earlier session's rows. In the scan path, rows whose `sessionId` differs from the
transcript's file name are skipped, so each block is posted once, from the transcript
that owns it. `--file` is exempt: a file you name yourself is processed as-is, because
its name is not a session id and filtering by it would drop every row.

A forked session copies rows too, but under its own `sessionId`; only their `uuid` is
unchanged. The scan gives each `uuid` to one transcript and skips it in the others, so
the shared time is posted once and the fork adds only what was done in it. This is
decided the first time a transcript is scanned and kept in its cursor, so it still holds
after Claude Code deletes the original. Transcripts that already have a cursor come
first, then new ones from oldest to newest (by creation time, or by last write where
Python does not expose it, as on Linux). `--file` is exempt here as well.

A cursor written before forks were recognized stays valid: that transcript keeps the
copied rows it already posted, and new work is posted once. The duplicates already in the
bucket are not removed.

A cursor written for a resumed transcript by a version without the `sessionId` filter
recorded the copied rows; it now fails the checkpointed-prefix check. Delete that one
cursor to let the transcript be re-imported. The re-import posts every row the transcript owns (the
copied rows stay filtered), so reconcile the events it already posted — both the
copied ones and its own — before deleting it, e.g. by `timestamp`, `duration` and
`session_id`.

### Wiring into Claude Code (or any harness with lifecycle hooks)

Point your harness's session-start / session-end hooks (for Claude Code:
`SessionStart` / `SessionEnd` in `settings.json`) at `emit-start` / `emit-end`,
passing the same `--session-id` to both. Do not use Claude Code's `Stop` hook for
`emit-end`: it fires after every response, so the first turn closes the session
and each later turn posts an empty 0s event. Keep both hooks synchronous (not
`async`): the end has to be posted before the process exits, and a very short session
can end before an `async` start is saved.

Give the `SessionStart` hook the matcher `startup|resume|clear`. Claude Code also
fires `SessionStart` after a compaction, with the same session id. A second
`emit-start` replaces the saved start, so the block would only cover the time after
the last compaction:

```json
{
  "hooks": {
    "SessionStart": [
      {
        "matcher": "startup|resume|clear",
        "hooks": [{ "type": "command", "command": "~/.claude/aw-hook.sh start", "timeout": 15 }]
      }
    ],
    "SessionEnd": [
      {
        "hooks": [{ "type": "command", "command": "~/.claude/aw-hook.sh end", "timeout": 15 }]
      }
    ]
  }
}
```

`aw-hook.sh` reads the session id from the JSON on stdin and calls `emit-start` or
`emit-end`; the [setup guide](https://timetobuildbob.com/blog/aw-watcher-agent-claude-code-setup/)
has a complete one.

### Per-tool activity

Tool calls go to a sibling bucket, `aw-watcher-agent-activity_<hostname>`
(type `app.agent.activity`). Adjacent calls with the same tool and status within
`--pulsetime` seconds (default 5) merge into one Timeline block.

Emit a single tool event yourself, e.g. from a post-tool hook:

```bash
aw-watcher-agent emit-activity --harness claude-code --session-id 8531 \
  --tool shell --status success --duration-ms 1200
```

### Per-tool activity from Codex (log-tailer)

Codex can't host an in-process hook, so `tail-codex` reads its rollout
transcripts (`~/.codex/sessions/YYYY/MM/DD/rollout-*.jsonl`), pairs each
`function_call` with its `function_call_output`, derives a coarse
`success` / `error` / `completed` status, and emits one activity event per call:

```bash
# Process every rollout written since the last run (the first run: only the latest)
aw-watcher-agent tail-codex

# Or a specific transcript, with a custom merge window
aw-watcher-agent tail-codex --file ~/.codex/sessions/2026/05/29/rollout-...jsonl --pulsetime 5
```

A cursor per transcript (in the same state directory) records what was already
emitted, so it is safe to run `tail-codex` repeatedly from a timer or after
each Codex run. Sessions that run side by side, or end before the next run, are all
picked up. A transcript that fails is reported and tried again on the next run, and a
`tail-codex` that starts while another one is running is skipped. To import an older session,
name it with `--file`.

A forked session, or a sub-agent given its parent's context, starts with copies of the
parent's calls. They are left out. If you forked the session yourself, they are recognized by comparing
with the parent's rollout. Once that is deleted, the copies are posted too.

If the server connection fails, the command stops with the same actionable
message as `tail-claude-code`. Start ActivityWatch (or correct `--server`) and
rerun it to continue from the last checkpoint.

Both `function_call` and `custom_tool_call` records are paired with their
corresponding outputs. Each accepted heartbeat checkpoints the call ID locally;
call IDs and call kinds are not added to ActivityWatch event data. On upgrade,
older function-only cursor indices are mapped to the same function call in the
mixed stream. Custom calls at or before that boundary are deliberately not
backfilled, so previously emitted function calls are never replayed. A cursor
is updated only after a new heartbeat is accepted.

## Command reference

| Command | Purpose |
|---------|---------|
| `ensure-bucket` | Create the session bucket if missing |
| `emit-start` | Record session start (zero-duration placeholder) |
| `emit-end` | Replace the placeholder with one event carrying duration + `--outcome` |
| `emit-activity` | Record one tool-activity heartbeat (`--tool` required) |
| `tail-codex` | Emit per-tool activity from a Codex rollout transcript |
| `tail-claude-code` | Emit session working blocks from Claude Code transcripts (no hooks) |

Run `aw-watcher-agent --version` to print the installed version.
Global flag: `--strict` (exit non-zero on errors), placed before the command:
`aw-watcher-agent --strict emit-end ...`. Run
`aw-watcher-agent <command> --help` for all options.

## Related

- [gptme-sessions](../gptme-sessions/README.md) — session tracking and
  analytics on the agent side (this watcher puts the same sessions on your
  ActivityWatch timeline).
- [gptme-activity-summary](../gptme-activity-summary/README.md) — summarizes
  agent activity, including ActivityWatch data.
