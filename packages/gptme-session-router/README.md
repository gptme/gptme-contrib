# gptme-session-router

Send a request from one place (a CLI, a Raycast command) to the running agent
session it belongs to, or start a new one, and get a notification when that
session answers. Clicking the notification switches tmux to the session's pane.

```
session-router route "add the regression test for the alias case"
→ queued for vtabs recent strip (0.91); you'll be notified when it answers
```

Claude Code first in v0.1 (Codex through a hook-drained inbox). Session discovery
and delivery live in `gptme-session-adapters`, which gptme's `chats` peers/send
also use, so every front end shares one implementation (see below).

## How it decides

Each live session has a **card**, kept fresh by a turn-end hook:

- metadata: title, cwd, git branch, status, idle time;
- the user's own last five typed requests in that session;
- a short summary (topic / now / open threads / what belongs here) written by a
  small model, refreshed at most every 5 minutes and only after new turns.

The router (Sonnet) reads the cards and the request and answers with a session
or "new", plus a confidence. At or above 0.8 the request is sent at once.
Below that, a picker opens (a tmux popup with fzf) listing the best candidates,
then "start a new session", then the rest.

These defaults come from replaying a few weeks of real typed prompts: cards with
all three parts routed 79% of prompts correctly with Sonnet (94% of follow-ups in
the same thread, 68% of switches, 52% of new topics), and at confidence ≥ 0.8 the
router was right 49 times out of 50 on half of all prompts. Metadata alone did no
better than "most recently active session".

## Safety rules

- **Transcripts are data.** Card and router prompts say so; nothing in a
  transcript is followed as an instruction.
- **Stable binding.** A choice (router or picker) is bound to the session id and
  its process id; delivery re-reads the live registry and refuses if the session
  is gone or was restarted.
- **Queued, not done.** Delivery means the session will see the message. The
  request is marked answered only when the session ends a turn after reading it.
- **No interrupts, no approvals.** Messages queue for the session's next tool
  boundary or turn. Sessions waiting on a permission prompt are not steerable.
- **No harness-process batches.** Card summaries and routing are API calls from
  one process; the only harness process is a single `claude -p` courier per
  delivered request (see `gptme_session_adapters.steer`).

Requests carry a marker (`[session-router request r-…]`); the receiving
session sees them as a cross-session message from another Claude session, so it
treats them as a teammate's request, not as user approval.

## Commands

| Command | |
|---|---|
| `session-router route TEXT` | decide, then send, start new, or open the picker (`--dry-run`, `--pick`) |
| `session-router list` | live sessions and card age |
| `session-router card ID [--refresh]` | one card |
| `session-router send ID TEXT` | send to a specific session |
| `session-router new TEXT [--cwd D]` | start a new session (tmux window) with TEXT as its first prompt |
| `session-router inbox` | recent requests, status and reply excerpts |
| `session-router jump r-…` | switch tmux to where a request went |

## Setup

1. Install: `uv tool install packages/gptme-session-router --with packages/gptme-session-adapters --with packages/gptme-sessions` (from a gptme-contrib checkout)
2. API key: `ANTHROPIC_API_KEY`, or the `[env]` table of gptme's
   `~/.config/gptme/config.local.toml`. It is read in-process and never printed.
3. Turn-end hook in `~/.claude/settings.json` (async, so it never delays a turn):
   ```json
   {"hooks": {"Stop": [{"hooks": [{"type": "command", "command": "session-router turn-end", "async": true}]}]}}
   ```
4. Raycast: symlink `raycast/send-to-agent-session.sh` into a Raycast
   script-commands directory.
5. Notifications with click-to-jump need `terminal-notifier`
   (`brew install terminal-notifier`). Jump uses vtabs (`~/.tmux/vtabs.py jump`)
   when installed, else `tmux switch-client`. Set `SESSION_ROUTER_TERMINAL_BUNDLE`
   to your terminal's bundle id (default Ghostty) so the click brings it forward.

State (cards, request records, worker log) lives in
`~/.local/state/gptme-session-router/` (mode 700).

## Where this sits

Three layers, one implementation of session discovery and delivery:

1. **gptme core** (`gptme.session_adapters`): an adapter registry behind
   `gptme chats peers`/`read`/`send`, the `chats` tool and gptme-server's
   external steer route.
2. **`gptme-session-adapters`** (this repo): the Claude Code and Codex adapters
   registered under that entry point, plus the hook-drained inbox. Installing it
   makes `chats` cross-harness, e.g. for a voice call driving sessions.
3. **This router**: cards, model routing, picker, Raycast and notifications, on
   top of `gptme_session_adapters.live`/`.steer` directly.

The router keeps its own small CLI rather than a `gptme-util chats route`
subcommand: `gptme-util` builds its subcommands from a fixed table (gptme
plugins can add chat slash-commands, not CLI commands), and the router should
run without gptme installed, from a Raycast hotkey and a turn-end hook in other
harnesses' sessions. Front ends that run inside gptme use the `chats` tool and
`chats send`, which reach the same adapters.

In v0.1 the answered-notification reads Claude Code transcripts only; for
Codex sessions a request shows as queued, and the inbox's `delivered/` receipts
record when the session picked it up.
