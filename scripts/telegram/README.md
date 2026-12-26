# Telegram bot for gptme

Talk to your gptme agent from Telegram.

## Create the bot

Open [@BotFather](https://t.me/BotFather), send `/newbot`, and copy the token.

## Run it

Start the bot from your agent's folder (the one with `gptme.toml`), or set
`AGENT_WORKSPACE` to it:

```bash
cd ~/my-agent
./gptme-contrib/scripts/telegram/telegram_bot.py
```

The script installs what it needs with [uv](https://docs.astral.sh/uv/). The
agent's model and API key come from your gptme configuration.

## What you get

- Each chat is an ordinary gptme conversation named `telegram-<folder>-<id>`,
  with the agent's tools, memory and settings. It goes on after a restart, and
  you can open it with `gptme-server`'s web interface or
  `gptme --name <name>`.
- Photos, PDFs and text files are attached to the message (all of an album,
  with its caption). Other files (voice
  messages too) are saved in `logs_telegram/files/`, and the agent gets the path.
- While it works, the agent says which tool it is running. A second message
  waits for its turn.

## Who can use it

**The agent runs tools, including a shell, without asking for confirmation.**
Only people in `TRUSTED_USERS` (user names or IDs, comma-separated) are
answered. With an empty list the bot answers nobody, and tells whoever writes
what to add. IDs are safer than user names, which can change hands. The agent
runs as your user, so it can read the bot's token and everything else you can.

## Settings

In `.env.telegram` in the agent's folder:

```bash
TELEGRAM_TOKEN=your_bot_token_here
TRUSTED_USERS=123456789
# MODEL=anthropic              # default: the agent's own setting
# GPTME_CMD=/path/to/gptme     # default: the gptme installed with the script (needs 0.40 or later)
```

If you don't know your ID, start the bot and send it a message: it tells you.

## Commands

- `/stop` - stop what the agent is doing
- `/clear` - start a new conversation (the old one is kept)
- `/help` - show the commands

## Keep it running

To start the bot again after a reboot, save this as
`~/.config/systemd/user/agent-telegram.service`, with your agent's folder in place
of `my-agent`:

```ini
[Service]
WorkingDirectory=%h/my-agent
ExecStart=%h/.local/bin/uv run gptme-contrib/scripts/telegram/telegram_bot.py
Restart=on-failure

[Install]
WantedBy=default.target
```

```bash
systemctl --user enable --now agent-telegram
loginctl enable-linger   # keep it running while you are logged out
```
