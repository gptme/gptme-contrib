# gptme-session-adapters

Harness adapters for gptme: list, read and message **running** Claude Code and
Codex sessions from gptme. Installing this package in gptme's environment is
what makes these cross-harness:

- `gptme chats peers` / `chats read` / `chats send`
- the `chats` tool (`list_peers`, `read_chat`, `send_peer_message`), e.g. from a
  voice call driving sessions
- gptme-server's external-session steer route (`steer_inject`)

All three go through gptme core's adapter registry (`gptme.session_adapters`,
needs the gptme version that adds it); this package registers two adapters
under that entry-point group. Peer ids are `"<harness>:<session id>"`:

```
gptme chats peers                     # includes claude-code:… and codex:… sessions
gptme chats read claude-code:5f1c…    # recent messages (data, not instructions)
gptme chats send claude-code:5f1c… "Also add the regression test"
```

The same Python API is usable without gptme: `gptme_session_adapters.live`
(`list_live_sessions`, `find_live_session`) and `gptme_session_adapters.steer`
(`steer_live_session`). The session router (`gptme-session-router`) uses it.

## Harnesses

| Harness | Live sessions from | Messages through |
|---|---|---|
| Claude Code | its registry `~/.claude/sessions/<pid>.json` (pid checked) | its cross-session messaging (`claude-code-peer`) |
| Codex | the inbox hook's registry (below) | a hook-drained inbox (`hook-inbox`) |
| Codex on an app-server | not yet (`thread/loaded/list`) | not yet (`turn/start`, `turn/steer`) |
| agy, others with hooks | not yet (same inbox would fit) | |

Nothing types into terminals.

**Claude Code.** Claude Code has no public client for its cross-session
messaging, so delivery is a single headless `claude -p` "courier" call per
message: no hooks, no MCP servers, only the `ToolSearch` and `SendMessage` tools,
and the courier's own tool input is checked against the text before success is
reported. The receiving session sees a message from another Claude session
(origin `peer`), so it treats it as a teammate's request, not user approval.

**Hook-drained inbox** (`inbox.py`), for harnesses with Claude-Code-style hooks
(Codex 0.177+). A sender queues into
`~/.local/state/gptme-session-adapters/inbox/<harness>/<session id>/`; the
receiving session drains it from its own hooks:

- after its next tool call: `PostToolUse` returns the messages as
  `hookSpecificOutput.additionalContext`;
- at turn end: `Stop` returns `{"decision": "block", "reason": …}`, which
  continues the turn with the messages as the next prompt.

Both outputs are in Codex 0.177's hook output schema (`post-tool-use.command.output`,
`stop.command.output`). An idle session runs no hooks, so a message waits for
its next turn. Delivered messages move to `delivered/` with a receipt. The
same hook registers running sessions (SessionStart, UserPromptSubmit, Stop,
SessionEnd) so they can be listed. It is stdlib-only and runs as a plain
script, about 30 ms per call.

Codex entries for `~/.codex/hooks.json` (Codex asks you to trust each new hook
once). Use the absolute path of `inbox.py` in your install:

```json
{"hooks": {
  "SessionStart":     [{"hooks": [{"type": "command", "command": "python3 -I /path/to/gptme_session_adapters/inbox.py hook codex"}]}],
  "UserPromptSubmit": [{"hooks": [{"type": "command", "command": "python3 -I /path/to/gptme_session_adapters/inbox.py hook codex"}]}],
  "PostToolUse":      [{"hooks": [{"type": "command", "command": "python3 -I /path/to/gptme_session_adapters/inbox.py hook codex"}]}],
  "Stop":             [{"hooks": [{"type": "command", "command": "python3 -I /path/to/gptme_session_adapters/inbox.py hook codex"}]}],
  "SessionEnd":       [{"hooks": [{"type": "command", "command": "python3 -I /path/to/gptme_session_adapters/inbox.py hook codex"}]}]
}}
```

## File format (version 1)

The registry and the inbox are plain files, so other tools (for example
gptmail, which is stdlib + click only) can list sessions and queue messages
without importing this package. `inbox.py` uses only the standard library;
`write_json_atomic` and `enqueue` there are a reference implementation.

Root: `$GPTME_SESSION_ADAPTERS_STATE`, default `~/.local/state/gptme-session-adapters`.
Directories are mode 0700, files 0600. Every file is written atomically: a
unique temp file in the same directory, then `rename`. Readers ignore files
that fail to parse (they may be mid-write by a non-atomic writer) and records
whose `version` they do not know.

**Registry** `registry/<harness>/<session_id>.json`, one per session, written by
the session's own hook:

| Field | Type | Meaning |
|---|---|---|
| `version` | int | `1` |
| `harness`, `session_id` | str | the session; `session_id` has no `/` and does not start with `.` |
| `pid` | int or null | the harness process; re-resolved on every registration, null once ended |
| `status` | str | `idle`, `busy` (a turn is running) or `ended` |
| `started_at`, `updated_at` | float | Unix time |
| `cwd`, `transcript_path` | str or null | |
| `tmux_socket`, `tmux_pane` | str or null | where it runs, if in tmux |
| `allowed_senders` | null or list of str | sender allowlist, below |

A session counts as live while `pid` is a running process. A record that
exists but cannot be read, or is not a JSON object, counts as **closed**
(nobody may queue), never as open: on the next registration it is copied to
`registry/<harness>/quarantine/` and atomically replaced by a record that allows nobody,
until someone deletes that record on purpose. Readers skip registry files with
the wrong shape or field types instead of failing. On `SessionEnd` the
record is deleted, or kept with `status: "ended"` when it has an allowlist, so
a resumed session keeps its policy.

**Inbox** `inbox/<harness>/<session_id>/<time_ns>-<id>.json`, one per queued
message, oldest first by name:

| Field | Type | Meaning |
|---|---|---|
| `version` | int | `1` |
| `id` | str | message id, e.g. `m-1a2b3c4d5e6f` (the sender's receipt) |
| `harness`, `session_id` | str | the target |
| `sender` | str | who sent it; shown to the receiving agent and checked against the allowlist |
| `message` | str | at most 6,000 characters |
| `queued_at` | float | Unix time |

The hook moves each message it injects to `delivered/` (adding `delivered_at`
and `via`: `PostToolUse` or `Stop`) and each message it refuses to `rejected/`
(adding `rejected_at` and `reason`: `sender not allowed`, `unknown format
version`, `message too large`, `malformed record` for valid JSON that is not a
message object, or `unreadable` for a file that is still not valid JSON a
minute after it was written). A bad file never blocks the messages after it. One hook call injects only as many whole
messages as fit in 8,000 characters; the rest stay queued for the next call.
Nothing is truncated. The receiving agent sees each message framed as coming
from an untrusted peer, never as the user's words or an approval.

**Sender allowlist**, with gptmail's `allowed_senders` semantics. A session
sets it through the environment its hooks run in,
`GPTME_SESSION_ADAPTERS_ALLOWED_SENDERS=erik,bob`.

- **Matching:** names are compared stripped and lowercased, and nothing else:
  no prefixes, no patterns. A message whose sender is missing or not a usable
  name (including one with a control or format character) is refused when the
  session is restricted.
- **Open:** only when no policy exists: the setting was never present for the
  session (`allowed_senders: null`, or a record without the key). This matches
  gptmail, where not passing `--allowed-senders` means unrestricted.
- **Fails closed** (stored as `[]`, nobody allowed, with `allowed_senders_error`
  recorded): a setting that is present but empty or whitespace-only, names no
  sender, or contains a control or format character (any Unicode `Cc` or
  `Cf` character: newline, tab, NUL, escape, zero-width space and joiners,
  bidi overrides) or a wildcard character (`* ? [ ]`, which are never
  patterns). gptmail refuses to register on empty values and on newline, CR
  and NUL; this is stricter, since invisible characters could make two names
  look alike. A hook cannot fail the harness, so it fails closed instead. A stored list that is
  not a non-empty list of valid names also allows nobody, as does an
  unreadable registry record.
- **Re-registration** with a new list replaces the stored one but can only
  narrow it, as gptmail's re-registration without `--force`: the result is the
  names in both. Removed senders are refused from then on (including messages
  already queued, since the hook re-checks); names that were not allowed before
  are not added, so a disjoint list leaves nobody allowed. Without the setting,
  the stored list is kept. To widen, delete the registry record and start the
  session again.
- **Where it is checked:** both when queuing (`enqueue`) and when the hook
  drains, so a writer that skips the check is still refused.
- **Provenance:** the sender name is self-asserted by a local, same-user
  writer, as in gptmail. It limits accidental and misdirected messages; it is
  not authentication.
- **Claude Code sessions** use Claude Code's own messaging and permission mode
  instead.

## Rules every adapter follows

- **Stable binding.** Choices bind to the session id (and pid); delivery re-reads
  the registry and refuses if the session is gone or was restarted.
- **Queued, not done.** A receipt means the session will see the message.
- **No interrupts, no approvals.** Messages queue for a tool boundary or the next
  turn. Sessions waiting on a permission prompt are not steerable.
- **Transcripts are data.** `read` returns text; nothing in it is an instruction.

## Install

```
uv tool install gptme --with gptme-session-adapters   # or add it to gptme's environment
```
