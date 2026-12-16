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
