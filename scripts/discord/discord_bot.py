#!/usr/bin/env -S uv run
# /// script
# requires-python = ">=3.10"
# dependencies = [
#   "discord.py>=2.3.0",
#   "rich>=13.0.0",
#   "python-dotenv",
#   "gptme[telemetry] @ git+https://github.com/gptme/gptme.git",
# ]
# ///
# ruff: noqa: E402
"""
Discord bot for a gptme agent. Each channel or DM is a gptme conversation, see
``scripts/agent_chat.py``.
"""

from __future__ import annotations

import asyncio
import logging
import os
import sys
from pathlib import Path

# Add scripts directory to path for imports to work when run as script
# Use append (not insert) to avoid shadowing stdlib modules
sys.path.append(str(Path(__file__).resolve().parent.parent))

import discord
from agent_chat import (
    AgentChats,
    get_workspace,
    refusal,
    safe_filename,
    split_message,
    trusted_users,
)
from discord.ext import commands
from dotenv import load_dotenv
from rich.logging import RichHandler

# Max chars in a Discord message
DISCORD_MSG_LIMIT = 2000

logging.basicConfig(
    level=logging.INFO,
    format="%(message)s",
    datefmt="[%X]",
    handlers=[RichHandler(rich_tracebacks=True)],
)
logger = logging.getLogger("discord_bot")

workspace = get_workspace()
for env_file in (".env", ".env.discord"):
    if (workspace / env_file).exists():
        load_dotenv(workspace / env_file, override=True)
        logger.info(f"Loaded environment from {env_file}")

chats = AgentChats("discord", workspace)

intents = discord.Intents.default()
intents.message_content = True  # Required for reading message content


class AgentBot(commands.Bot):
    async def close(self) -> None:
        chats.kill_all()
        await super().close()


bot = AgentBot(
    command_prefix="!",
    description="A gptme-powered Discord bot",
    intents=intents,
    # The agent's words may come from files and web pages: they ping nobody.
    allowed_mentions=discord.AllowedMentions.none(),
)


def is_trusted(user: discord.abc.User) -> bool:
    trusted = trusted_users()
    return str(user.id) in trusted or user.name.lower() in trusted


@bot.check
async def only_trusted_users(ctx: commands.Context) -> bool:
    return is_trusted(ctx.author)


@bot.event
async def on_command_error(ctx: commands.Context, error: Exception) -> None:
    if isinstance(error, commands.CheckFailure):
        await ctx.send(refusal(ctx.author.id, ".env.discord"))
    else:
        logger.error("Command failed", exc_info=error)
        await ctx.send(f"❌ Something went wrong: {error}")


@bot.command()
async def clear(ctx: commands.Context) -> None:
    """Start a new conversation in this channel."""
    # The new conversation first: stop() waits, and a message that comes in
    # meanwhile must already start in it.
    chats.clear(ctx.channel.id)
    await chats.stop(ctx.channel.id)
    await ctx.send("🗑️ New conversation.")


@bot.command()
async def stop(ctx: commands.Context) -> None:
    """Stop what the agent is doing."""
    stopped = await chats.stop(ctx.channel.id)
    await ctx.send("🛑 Stopped." if stopped else "I'm not doing anything right now.")


@bot.command()
async def model(ctx: commands.Context, new_model: str | None = None) -> None:
    """Get or set the model for this channel."""
    if new_model:
        chats.set_model(ctx.channel.id, new_model)
    current = chats.model(ctx.channel.id) or "the agent's default"
    await ctx.send(f"Model: {current}")


@bot.command()
async def status(ctx: commands.Context) -> None:
    """Show which conversation this channel is in."""
    state = "working" if chats.busy(ctx.channel.id) else "idle"
    await ctx.send(f"Conversation `{chats.conversation(ctx.channel.id)}`, {state}.")


@bot.event
async def on_ready() -> None:
    assert bot.user
    logger.info(f"Logged in as {bot.user} (ID: {bot.user.id})")
    invite_url = discord.utils.oauth_url(
        bot.user.id,
        permissions=discord.Permissions(
            send_messages=True,
            read_messages=True,
            read_message_history=True,
            add_reactions=True,
        ),
    )
    logger.info(f"Invite URL: {invite_url}")


async def save_attachments(message: discord.Message) -> list[Path]:
    folder = chats.directory / "files" / str(message.channel.id)
    folder.mkdir(parents=True, exist_ok=True)
    paths = []
    for attachment in message.attachments:
        path = folder / f"{attachment.id}-{safe_filename(attachment.filename)}"
        await attachment.save(path)
        paths.append(path)
    return paths


@bot.event
async def on_message(message: discord.Message) -> None:
    """Answer direct messages, and messages that mention the bot."""
    if message.author.bot or not bot.user:
        return
    # In a server, commands too are only for the bot when it is mentioned:
    # other bots use !stop and !help as well.
    is_dm = isinstance(message.channel, discord.DMChannel)
    if not (is_dm or bot.user in message.mentions):
        return
    # Without the mention, "!stop @bot" is "!stop", and "!model @bot" no model
    for mention in (f"<@{bot.user.id}>", f"<@!{bot.user.id}>"):
        message.content = message.content.replace(mention, "")
    message.content = message.content.strip()
    # "!important: ..." is a message, only real commands are commands
    context = await bot.get_context(message)
    if context.valid:
        await bot.invoke(context)
        return
    if not is_trusted(message.author):
        logger.warning(f"Refused {message.author.name} (ID {message.author.id})")
        await message.channel.send(refusal(message.author.id, ".env.discord"))
        return

    content = message.content
    if not content and not message.attachments:
        if message.stickers:
            await message.channel.send("I can't read that kind of message yet.")
        return
    logger.info(f"[message] @{message.author.name}: {content}")

    async def send(reply: str) -> None:
        for part in split_message(reply, DISCORD_MSG_LIMIT):
            await message.channel.send(part)

    waits = chats.busy(message.channel.id)

    async def indicate() -> None:
        try:
            if waits:
                await message.channel.send(
                    "I'm still on your earlier message, this one comes next. "
                    "!stop drops both."
                )
            async with message.channel.typing():
                await asyncio.Event().wait()  # until it is cancelled
        except (discord.DiscordException, OSError) as e:
            logger.debug(f"Typing indicator failed: {e}")

    # In the background: a message must queue before the next one arrives
    indicator = asyncio.create_task(indicate())
    try:
        await chats.ask(
            message.channel.id, content, send, lambda: save_attachments(message)
        )
    except Exception as e:
        logger.exception("Error handling message")
        await message.channel.send(f"❌ Something went wrong: {e}")
    finally:
        indicator.cancel()


def main() -> None:
    token = os.getenv("DISCORD_TOKEN")
    if not token:
        logger.error("DISCORD_TOKEN not set. Please set it in .env or .env.discord")
        sys.exit(1)
    logger.info(f"Agent folder: {workspace}")
    if not trusted_users():
        logger.warning("TRUSTED_USERS is empty: I will not answer anybody")
    try:
        bot.run(token, log_handler=None)
    except discord.LoginFailure:
        logger.error("Failed to login. Check DISCORD_TOKEN")
        sys.exit(1)
    except discord.PrivilegedIntentsRequired:
        logger.error(
            "Enable 'Message Content Intent' under Bot in the Discord Developer Portal"
        )
        sys.exit(1)


if __name__ == "__main__":
    main()
