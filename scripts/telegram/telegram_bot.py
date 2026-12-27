#!/usr/bin/env -S uv run
# /// script
# requires-python = ">=3.10"
# dependencies = [
#   "python-telegram-bot[rate-limiter]>=21.0",
#   "rich>=13.0.0",
#   "python-dotenv",
#   "gptme[telemetry] @ git+https://github.com/gptme/gptme.git",
# ]
# ///
# ruff: noqa: E402
# mypy: ignore-errors
"""
Telegram bot for a gptme agent. Each chat is a gptme conversation, see
``scripts/agent_chat.py``.

Note: mypy errors are ignored because python-telegram-bot types are not
available in the pre-commit environment.
"""

from __future__ import annotations

import asyncio
import html
import logging
import os
import re
import sys
from pathlib import Path

# Add scripts directory to path for imports
sys.path.append(str(Path(__file__).resolve().parent.parent))

from agent_chat import (
    AgentChats,
    get_workspace,
    refusal,
    safe_filename,
    split_message,
    trusted_users,
)
from dotenv import load_dotenv
from rich.logging import RichHandler

# Telegram allows 4096 characters
TELEGRAM_MSG_LIMIT = 4000
# Telegram sends an album as separate updates; they arrive within this time
ALBUM_WAIT = 1.5

logging.basicConfig(
    level=logging.INFO,
    format="%(message)s",
    datefmt="[%X]",
    handlers=[RichHandler(rich_tracebacks=True)],
)
# httpx logs every request URL, and the URL contains the bot token
logging.getLogger("httpx").setLevel(logging.WARNING)
logger = logging.getLogger("telegram_bot")


def for_the_bot(
    text: str, private: bool, username: str, reply_to_bot: bool
) -> str | None:
    """The text meant for the bot, or None if the message isn't for it.

    In a group the bot answers only when it is named (@name) or replied to,
    as the Discord bot does, not to every message people send each other.
    """
    mention = (
        re.compile(rf"@{re.escape(username)}\b", re.IGNORECASE) if username else None
    )
    if mention and mention.search(text):
        return mention.sub("", text).strip()
    return text if private or reply_to_bot else None


HELP = (
    "Send me a message, a photo or a file.\n\n"
    "/stop - stop what I am doing\n"
    "/clear - start a new conversation\n"
    "/help - show this"
)


def to_html(text: str) -> str:
    """The Markdown an agent usually writes, as Telegram's HTML."""
    parts = re.split(r"^```[^\n]*\n(.*?)^```[ \t]*$", text, flags=re.M | re.S)
    for i, part in enumerate(parts):
        part = html.escape(part, quote=False)
        if i % 2:
            parts[i] = f"<pre>{part.removesuffix(chr(10))}</pre>"
            continue
        spans = re.split(r"`([^`\n]+)`", part)
        for j, span in enumerate(spans):
            if j % 2:
                spans[j] = f"<code>{span}</code>"
                continue
            span = re.sub(r"^#{1,6} +(.+)$", r"<b>\1</b>", span, flags=re.M)
            spans[j] = re.sub(r"\*\*([^*\n]+)\*\*", r"<b>\1</b>", span)
        parts[i] = "".join(spans)
    return "".join(parts)


def main() -> None:
    """Run the bot."""
    try:
        from telegram import Update
        from telegram.constants import ChatAction, ParseMode
        from telegram.error import BadRequest, TelegramError
        from telegram.ext import (
            AIORateLimiter,
            Application,
            CommandHandler,
            MessageHandler,
            filters,
        )
    except ImportError:
        logger.error(
            "python-telegram-bot not installed. Run: pip install python-telegram-bot"
        )
        sys.exit(1)

    workspace = get_workspace()
    for env_file in (".env", ".env.telegram"):
        if (workspace / env_file).exists():
            load_dotenv(workspace / env_file, override=True)
            logger.info(f"Loaded environment from {env_file}")

    token = os.getenv("TELEGRAM_TOKEN")
    if not token:
        logger.error("TELEGRAM_TOKEN not set. Please set it in .env or .env.telegram")
        sys.exit(1)

    chats = AgentChats("telegram", workspace)
    logger.info(f"Agent folder: {workspace}")
    if trusted_users():
        logger.info(f"Trusted users: {sorted(trusted_users())}")
    else:
        logger.warning("TRUSTED_USERS is empty: I will not answer anybody")

    async def allowed(update: Update) -> bool:
        message, user = update.effective_message, update.effective_user
        if message is None or user is None:
            return False
        trusted = trusted_users()
        if str(user.id) in trusted or (user.username or "").lower() in trusted:
            return True
        logger.warning(f"Refused @{user.username} (ID {user.id})")
        await message.reply_text(refusal(user.id, ".env.telegram"))
        return False

    async def help_command(update: Update, context: object) -> None:
        if await allowed(update):
            await update.effective_message.reply_text(HELP)

    async def clear_command(update: Update, context: object) -> None:
        if not await allowed(update):
            return
        chat_id = update.effective_chat.id
        # The new conversation first: stop() waits, and a message that comes in
        # meanwhile must already start in it.
        chats.clear(chat_id)
        await chats.stop(chat_id)
        await update.effective_message.reply_text("🗑️ New conversation.")

    async def stop_command(update: Update, context: object) -> None:
        if not await allowed(update):
            return
        stopped = await chats.stop(update.effective_chat.id)
        await update.effective_message.reply_text(
            "🛑 Stopped." if stopped else "I'm not doing anything right now."
        )

    albums: dict[tuple[int, str], list] = {}

    def caption(messages: list) -> str:
        return next((m.text or m.caption for m in messages if m.text or m.caption), "")

    async def handle_message(update: Update, context: object) -> None:
        message = update.effective_message
        if message is None:
            return
        # An album (several photos sent together) is one message to the agent:
        # the first update takes its place in the chat and collects the others,
        # which carry no caption.
        album = [message]
        key = (message.chat_id, str(message.media_group_id or message.message_id))
        if message.media_group_id:
            if key in albums:
                albums[key].append(message)
                return
            albums[key] = album
        private = message.chat.type == "private"
        reply = message.reply_to_message
        reply_to_bot = bool(
            reply and reply.from_user and reply.from_user.id == context.bot.id
        )
        text = for_the_bot(
            caption(album), private, context.bot.username or "", reply_to_bot
        )
        if text is None or not await allowed(update):
            if message.media_group_id:  # the rest of the album is not for the bot
                await asyncio.sleep(ALBUM_WAIT)
                albums.pop(key, None)
            return
        chat_id = message.chat_id

        def attachment_of(m):
            attachment = m.effective_attachment
            if isinstance(attachment, list | tuple):  # a photo comes in several sizes
                attachment = attachment[-1] if attachment else None
            return attachment

        if (first := attachment_of(message)) is not None and not hasattr(
            first, "get_file"
        ):
            albums.pop(key, None)
            await message.reply_text("I can't read that kind of message yet.")
            return
        if not text and first is None:
            albums.pop(key, None)
            return
        logger.info(f"[message] @{update.effective_user.username}: {text}")

        async def send(reply: str) -> None:
            for part in split_message(reply, TELEGRAM_MSG_LIMIT):
                try:
                    await message.reply_text(to_html(part), parse_mode=ParseMode.HTML)
                except BadRequest:  # markup Telegram can't parse
                    await message.reply_text(part)

        async def fetch() -> list[Path]:
            if message.media_group_id:
                # In the chat's turn, so that /stop ends the wait and a message
                # sent after the album is answered after it
                try:
                    await asyncio.sleep(ALBUM_WAIT)
                finally:
                    albums.pop(key, None)
                album.sort(key=lambda m: m.message_id)
            paths = []
            folder = chats.directory / "files" / str(chat_id)
            for m in album:
                attachment = attachment_of(m)
                if attachment is None or not hasattr(attachment, "get_file"):
                    continue
                name = getattr(attachment, "file_name", None)
                # Fails for files over 20 MB; error_handler tells the user.
                file = await attachment.get_file()
                if not name:
                    name = Path(file.file_path or "file").name
                folder.mkdir(parents=True, exist_ok=True)
                path = folder / f"{m.message_id}-{safe_filename(name)}"
                await file.download_to_drive(path)
                paths.append(path)
            return paths

        def prompt_text() -> str:  # the caption may be on any photo of an album
            return (
                for_the_bot(
                    caption(album),
                    private,
                    context.bot.username or "",
                    reply_to_bot,
                )
                or ""
            )

        waits = chats.busy(chat_id)

        async def indicate() -> None:
            if waits:
                try:
                    await message.reply_text(
                        "I'm still on your earlier message, this one comes next. "
                        "/stop drops both."
                    )
                except TelegramError as e:
                    logger.debug(f"Could not say that it waits: {e}")
            while True:
                try:
                    await context.bot.send_chat_action(chat_id, ChatAction.TYPING)
                except TelegramError as e:
                    logger.debug(f"Typing indicator failed: {e}")
                await asyncio.sleep(4)

        # In the background: a message must queue before the next one arrives
        indicator = asyncio.create_task(indicate())
        try:
            await chats.ask(chat_id, prompt_text, send, fetch)
        finally:
            indicator.cancel()
            albums.pop(key, None)

    async def error_handler(update: object, context: object) -> None:
        err = context.error
        logger.error(f"Exception while handling an update: {err}", exc_info=err)
        if isinstance(update, Update) and update.effective_message:
            await update.effective_message.reply_text(f"❌ Something went wrong: {err}")

    class StoppingApplication(Application):
        async def stop(self) -> None:
            chats.kill_all()  # or stopping would wait for the running answers
            await super().stop()

    # Updates run concurrently, or /stop would wait for the answer it should stop
    application = (
        Application.builder()
        .application_class(StoppingApplication)
        .token(token)
        .concurrent_updates(True)
        .rate_limiter(AIORateLimiter(max_retries=3))  # many steps, many messages
        .build()
    )
    application.add_handler(CommandHandler(["start", "help"], help_command))
    application.add_handler(CommandHandler("clear", clear_command))
    application.add_handler(CommandHandler("stop", stop_command))
    application.add_handler(
        MessageHandler(
            filters.UpdateType.MESSAGE & ~filters.StatusUpdate.ALL, handle_message
        )
    )
    application.add_error_handler(error_handler)

    logger.info("Starting Telegram bot...")
    application.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
