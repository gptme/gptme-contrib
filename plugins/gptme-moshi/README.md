# gptme-moshi

Push a [Moshi](https://getmoshi.app) inbox notification when a [gptme](https://gptme.org) session needs you: when the agent finishes its turn, and when a tool confirmation or question is about to wait for your answer.

**Status:** experimental. Requires `moshi-hook` (the Moshi host daemon/CLI) on `PATH`.

## What it sends

| gptme event | Card |
|---|---|
| `turn.post` (agent done, waiting for your prompt) | `<workspace>: turn done`, body = first 200 chars of the last assistant message |
| `turn.blocked`, confirmation | `<workspace>: <tool> needs approval`, body = the confirmation summary |
| `turn.blocked`, elicitation | `<workspace>: question for you`, body = the question |

`turn.blocked` was added in gptme/gptme#5420. On older gptme releases the plugin registers only `turn.post`.

Notifications are one-way. The plugin never answers a confirmation; approving from the phone (`moshi-hook ask`) is deliberately out of scope.

## When it stays quiet

- `moshi-hook` is not installed.
- The session is not inside tmux or zellij, so the phone has no pane to open.
- The chat is non-interactive (`gptme --non-interactive`): nobody waits on a headless turn, and notifying each one floods the inbox. This applies to `turn.post` only; a headless run that blocks on a prompt still notifies.
- `GPTME_MOSHI_NOTIFY=0` is set.

`GPTME_MOSHI_NOTIFY=1` skips the tmux/zellij check.

Delivery runs on a background thread with a 15 s timeout, and `moshi-hook notify` exits 0 when it cannot deliver, so a missing daemon never delays or breaks a session.

## Install

Install into the same Python environment as gptme. The package registers itself through the `gptme.plugins` entry point (as `gptme_moshi`):

```sh
pip install "git+https://github.com/gptme/gptme-contrib#subdirectory=plugins/gptme-moshi"
# or, for a pipx-installed gptme:
pipx inject gptme "git+https://github.com/gptme/gptme-contrib#subdirectory=plugins/gptme-moshi"
```

If you restrict plugins with `[plugins] enabled = [...]`, add `"gptme_moshi"` to that list.

## Without the plugin

gptme also exposes `turn.blocked` as a project script hook (gptme/gptme#5429), so a blocked-only notification needs no Python:

```toml
# gptme.toml
[[hooks.scripts]]
event = "turn.blocked"
command = 'moshi-hook notify --source gptme --title "gptme: $GPTME_TURN_BLOCKED_KIND" -- "$GPTME_TURN_BLOCKED_SUMMARY"'
```

The plugin adds the turn-done notification and the tmux/interactive gating.
