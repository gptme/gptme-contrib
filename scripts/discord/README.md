# Discord bot for gptme

Talk to your gptme agent from Discord: in direct messages, or by mentioning it
in a channel.

## Create the bot

1. Go to <https://discord.com/developers/applications> and click "New Application".
2. Under "Bot", copy the token and turn on "Message Content Intent".
3. Start the bot (below). It logs an invite URL; open it to add the bot to a server.

## Run it

Start the bot from your agent's folder (the one with `gptme.toml`), or set
`AGENT_WORKSPACE` to it:

```bash
cd ~/my-agent
./gptme-contrib/scripts/discord/discord_bot.py
```

The script installs what it needs with [uv](https://docs.astral.sh/uv/). The
agent's model and API key come from your gptme configuration.

## What you get

- Each channel or direct message is an ordinary gptme conversation named `discord-<folder>-<id>`,
  with the agent's tools, memory and settings. It goes on after a restart, and
  you can open it with `gptme-server`'s web interface or
  `gptme --name <name>`.
- Photos, PDFs and text files are attached to the message. Other files (voice
  messages too) are saved in `logs_discord/files/`, and the agent gets the path.
- While it works, the agent says which tool it is running. A second message
  waits for its turn.

## Who can use it

**The agent runs tools, including a shell, without asking for confirmation.**
Only people in `TRUSTED_USERS` (user names or IDs, comma-separated) are
answered. With an empty list the bot answers nobody, and tells whoever writes
what to add. IDs are safer than user names, which can change hands. The agent
runs as your user, so it can read the bot's token and everything else you can.

## Settings

In `.env.discord` in the agent's folder:

```bash
DISCORD_TOKEN=your_bot_token_here
TRUSTED_USERS=123456789
# MODEL=anthropic              # default: the agent's own setting
# GPTME_CMD=/path/to/gptme     # default: the gptme installed with the script (needs 0.40 or later)
```

If you don't know your ID, start the bot and send it a direct message: it tells you.

The agent sees the messages addressed to it, not the rest of a channel's history.
Its replies never ping anybody.

## Commands

In a server, start a command with a mention of the bot too (`!stop @my-agent`), as
other bots use the same words. In a direct message the command alone is enough.

- `!stop` - stop what the agent is doing
- `!clear` - start a new conversation (the old one is kept)
- `!model [name]` - show or set the model for this channel
- `!status` - show the conversation's name
- `!help` - show the commands

## Keep it running

To start the bot again after a reboot, save this as
`~/.config/systemd/user/agent-discord.service`, with your agent's folder in place
of `my-agent`:

```ini
[Service]
WorkingDirectory=%h/my-agent
ExecStart=%h/.local/bin/uv run gptme-contrib/scripts/discord/discord_bot.py
Restart=on-failure

[Install]
WantedBy=default.target
```

```bash
systemctl --user enable --now agent-discord
loginctl enable-linger   # keep it running while you are logged out
```
