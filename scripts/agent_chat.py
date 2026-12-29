"""What the Telegram and Discord bots share: one chat is one gptme conversation.

Each message runs ``gptme --name <channel>-<agent>-<chat>`` in the agent's folder,
so the agent answers with its own tools, memory and settings, and the chat goes on
after a restart (and shows up in ``gptme-server``'s web interface).
"""

from __future__ import annotations

import asyncio
import atexit
import hashlib
import json
import logging
import mimetypes
import os
import re
import signal
from collections import deque
from collections.abc import Awaitable, Callable
from pathlib import Path

logger = logging.getLogger("agent_chat")

Send = Callable[[str], Awaitable[None]]
Fetch = Callable[[], Awaitable[list[Path]]]

# Seconds a tool runs before the chat is told about it
ANNOUNCE_AFTER = 3.0
# Seconds a stopped gptme gets to clean up its shell jobs before it is killed
STOP_GRACE = 10
# Longest JSON line read from gptme (a message with a large tool output)
LINE_LIMIT = 64 * 1024 * 1024
# Fence languages that gptme runs as a tool call. Others, like bash and python,
# are code samples for the reader. A copy of gptme-sessions' list, because the
# bots run without that package; tests/test_chat_bots.py compares the two.
TOOL_LANGS = set(
    "append browser choice clarify complete computer elicit form gh gptme_tool "
    "hashline_edit ipython mcp memory morph patch patch_many progress py read "
    "request_tool_change restart save shell tmux todo vent watch yield".split()
)
FENCE = re.compile(r"^(`{3,})(.*)$")
NATIVE_CALL = re.compile(r"^@([\w-]+)\([^)\n]*\):[ \t]*", re.MULTILINE)
THINKING = re.compile(r"^(?:\s*<think(ing)?>.*?(</think(ing)?>|$))+", re.DOTALL)


def get_workspace() -> Path:
    """The agent's folder: ``AGENT_WORKSPACE``, else where the bot was started."""
    return Path(os.environ.get("AGENT_WORKSPACE") or Path.cwd()).expanduser().resolve()


def trusted_users() -> set[str]:
    """User names and IDs from ``TRUSTED_USERS``, lower-cased."""
    users = os.environ.get("TRUSTED_USERS", "").split(",")
    return {u.strip().lstrip("@").lower() for u in users if u.strip()}


def refusal(user_id: int | str, env_file: str) -> str | None:
    """What to tell somebody who is not on the list."""
    if trusted_users():
        return f"Sorry, you are not on my list of users. Your ID is {user_id}."
    return (
        "I don't answer anybody yet, because my list of users is empty. "
        f"To put yourself on it, add TRUSTED_USERS={user_id} to {env_file} "
        "and restart me."
    )


def split_message(text: str, limit: int) -> list[str]:
    """Split text into chat-sized parts, closing and reopening code fences."""
    parts: list[str] = []
    fence = ""
    while text:
        head = f"{fence}\n" if fence else ""
        if len(head) + len(text) <= limit:
            parts.append(head + text)
            break
        room = limit - len(head) - len("\n```")
        cut = text.rfind("\n", 1, room)
        if cut < room // 2:
            cut = text.rfind(" ", 1, room)
        if cut < room // 2:
            cut = room
        part = head + text[:cut]
        text = text[cut:].removeprefix("\n")
        fences = re.findall(r"^```[\w+-]{0,20}", part, re.MULTILINE)
        fence = fences[-1] if len(fences) % 2 else ""
        parts.append(f"{part}\n```" if fence else part)
    return parts


def _describe(tool: str, detail: str) -> str:
    return f"{tool}: {detail[:100]}" if detail else tool


def split_tool_calls(content: str) -> tuple[str, list[str]]:
    """Separate what the agent says from the tools it calls.

    Returns the text without tool calls, and one short line per call.
    """
    text, calls, _ = _split(content)
    return text, calls


def _split(content: str) -> tuple[str, list[str], str]:
    """``split_tool_calls``, and the tool calls as they were written."""
    calls: list[str] = []
    kept: list[str] = []
    raw: list[str] = []
    lines = content.split("\n")
    i = 0
    while i < len(lines):
        opening = FENCE.match(lines[i])
        if not opening:
            kept.append(lines[i])
            i += 1
            continue
        fence, info = opening.group(1), opening.group(2).strip()
        # Blocks may nest: a fence with a language opens, a bare one closes.
        depth, end = 0, i + 1
        while end < len(lines):
            inner = FENCE.match(lines[end])
            if inner and len(inner.group(1)) == len(fence):
                if inner.group(2).strip():
                    depth += 1
                elif depth:
                    depth -= 1
                else:
                    break
            end += 1
        lang = info.split(" ", 1)[0]
        if lang in TOOL_LANGS:
            args = info[len(lang) :].strip()
            body = [line for line in lines[i + 1 : end] if line.strip()]
            detail = args or (body[0].strip() if body else "")
            calls.append(_describe(lang, detail))
            raw.extend(lines[i : end + 1])
        else:
            kept.extend(lines[i : end + 1])
        i = end + 1
    text = "\n".join(kept)

    decoder = json.JSONDecoder()
    while match := NATIVE_CALL.search(text):
        try:
            args, stop = decoder.raw_decode(text, match.end())
        except ValueError:
            break
        values = args.values() if isinstance(args, dict) else []
        detail = next((v.strip() for v in values if isinstance(v, str)), "")
        calls.append(_describe(match.group(1), detail.split("\n")[0]))
        raw.append(text[match.start() : stop])
        text = text[: match.start()] + text[stop:]
    return re.sub(r"\n{3,}", "\n\n", text).strip(), calls, "\n".join(raw)


def safe_filename(name: str) -> str:
    """A file name without folders, spaces or a leading dot."""
    return re.sub(r"[^\w.-]+", "_", Path(name).name).lstrip(".")[-80:] or "file"


def build_prompt(text: str, files: list[Path]) -> str:
    """The message as gptme gets it, with the files the user sent."""
    # A leading slash would make gptme run it as a command (/exit, /undo, ...).
    lines = [f"Message: {text}" if text.startswith("/") else text] if text else []
    for path in files:
        kind = mimetypes.guess_type(path.name)[0] or ""
        if kind.startswith(("image/", "text/")) or kind == "application/pdf":
            lines.append(f"@{path}")  # gptme attaches what is named with @
        else:
            lines.append(f"(I sent you a file, {kind or 'type unknown'}: {path})")
    return "\n".join(lines)


class AgentChats:
    """The conversations of one chat app with one agent."""

    def __init__(self, channel: str, workspace: Path):
        self.channel = channel
        self.workspace = workspace
        self.directory = workspace / f"logs_{channel}"
        self._state_file = self.directory / "chats.json"
        self._locks: dict[str, asyncio.Lock] = {}
        self._stops: dict[str, int] = {}
        self._running: dict[str, asyncio.subprocess.Process] = {}
        atexit.register(self.kill_all)  # a second Ctrl+C can skip the bot's cleanup

    # Settings per chat: {"generation": int, "model": str}

    def _load(self) -> dict[str, dict]:
        try:
            state: dict[str, dict] = json.loads(
                self._state_file.read_text(encoding="utf-8")
            )
        except FileNotFoundError:
            return {}
        return state

    def _update(self, chat_id: int, key: str, value: object) -> None:
        state = self._load()
        state.setdefault(str(chat_id), {})[key] = value
        self.directory.mkdir(parents=True, exist_ok=True)
        temporary = self._state_file.with_suffix(".tmp")
        temporary.write_text(json.dumps(state, indent=2), encoding="utf-8")
        temporary.replace(self._state_file)

    def conversation(self, chat_id: int) -> str:
        """Name of the gptme conversation this chat is in."""
        agent = re.sub(r"[^\w]+", "-", self.workspace.name).strip("-") or "agent"
        # gptme keeps all conversations in one folder: two agents in folders
        # of the same name must not share one.
        where = str(self.workspace.resolve()).encode()
        name = (
            f"{self.channel}-{agent}-{hashlib.sha256(where).hexdigest()[:6]}-{chat_id}"
        )
        generation = self._load().get(str(chat_id), {}).get("generation", 0)
        return f"{name}-{generation}" if generation else name

    def clear(self, chat_id: int) -> None:
        """Start a new conversation. The old one is kept."""
        generation = self._load().get(str(chat_id), {}).get("generation", 0)
        self._update(chat_id, "generation", generation + 1)

    def model(self, chat_id: int) -> str | None:
        return self._load().get(str(chat_id), {}).get("model") or os.environ.get(
            "MODEL"
        )

    def set_model(self, chat_id: int, model: str) -> None:
        self._update(chat_id, "model", model)

    def busy(self, chat_id: int) -> bool:
        lock = self._locks.get(str(chat_id))
        return lock is not None and lock.locked()

    async def stop(self, chat_id: int) -> bool:
        """Stop the running answer and drop the waiting ones."""
        if not self.busy(chat_id):
            return False
        key = str(chat_id)
        self._stops[key] = self._stops.get(key, 0) + 1
        if process := self._running.get(key):
            _signal_group(process, signal.SIGTERM)
            try:
                await asyncio.wait_for(process.wait(), STOP_GRACE)
            except asyncio.TimeoutError:
                pass
            # Also what outlived gptme: it holds the pipes, which keeps the
            # answer from ending, and there is no leader left to signal.
            _kill_group(process.pid, signal.SIGKILL)
        return True

    def kill_all(self) -> None:
        """For shutdown: don't leave agents running without their bot."""
        for key in self._locks:
            self._stops[key] = self._stops.get(key, 0) + 1
        # Also runs at atexit, when there is no event loop for a grace timer.
        for process in self._running.values():
            _kill_group(process.pid, signal.SIGKILL)

    async def ask(
        self,
        chat_id: int,
        text: str | Callable[[], str],
        send: Send,
        fetch: Fetch | None = None,
    ) -> None:
        """Answer one message, sending the reply through ``send`` as it comes.

        ``fetch`` downloads the message's files; it runs once it is this
        message's turn, so that messages stay in the order they came. For the
        same reason, don't wait for the chat server before calling this.
        ``text`` may be a function, called after ``fetch``, for a message that
        is only complete by then.
        """
        key = str(chat_id)
        stops = self._stops.get(key, 0)
        async with self._locks.setdefault(key, asyncio.Lock()):
            if self._stops.get(key, 0) != stops:
                return
            files = await fetch() if fetch else []
            prompt = build_prompt(text() if callable(text) else text, files)
            if self._stops.get(key, 0) != stops:
                return
            await self._run(chat_id, prompt, send, stops)

    async def _run(self, chat_id: int, prompt: str, send: Send, stops: int) -> None:
        key = str(chat_id)
        command = [
            os.environ.get("GPTME_CMD") or "gptme",
            "--name",
            self.conversation(chat_id),
            "--non-interactive",
            "--stop-on-answer",
            "--output-format",
            "json",
        ]
        if model := self.model(chat_id):
            command += ["--model", model]
        # Keeps the bot's token out of `env` output. It is not isolation: the
        # agent runs as the same user and can read the .env files.
        env = {
            k: v
            for k, v in os.environ.items()
            if k not in ("TELEGRAM_TOKEN", "DISCORD_TOKEN")
        } | {"COLUMNS": "10000"}  # or the last line of an error is a fragment
        process = await asyncio.create_subprocess_exec(
            *command,
            "--",
            prompt,
            cwd=self.workspace,
            env=env,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=True,
            limit=LINE_LIMIT,
        )
        self._running[key] = process
        errors: deque[str] = deque(maxlen=5)

        async def read_errors() -> None:
            assert process.stderr
            try:
                async for line in process.stderr:
                    if decoded := line.decode(errors="replace").strip():
                        errors.append(decoded)
            except ValueError:
                errors.append("gptme stderr exceeded the output line limit")
                _kill_group(process.pid, signal.SIGKILL)

        async def reap_descendants() -> None:
            # Process.wait() can wait for inherited pipes as well as the
            # leader, so observe its returncode independently of the readers.
            while process.returncode is None:
                await asyncio.sleep(0.1)
            _kill_group(process.pid, signal.SIGKILL)

        reader = asyncio.create_task(read_errors())
        reaper = asyncio.create_task(reap_descendants())
        said = False

        async def say(text: str) -> None:
            nonlocal said
            if text and self._stops.get(key, 0) == stops:
                said = True
                try:
                    await send(text)
                except Exception:  # a lost message must not end the agent's work
                    logger.exception("Could not send a reply")

        # A message with tool calls, until we have seen that they ran: a code
        # block in a final answer looks like one and must not get lost.
        held = ""
        announce_at: float | None = None  # None once the chat was told
        clock = asyncio.get_running_loop().time

        try:
            if self._stops.get(key, 0) != stops:  # stopped while it was starting
                return
            assert process.stdout
            while self._stops.get(key, 0) == stops:
                wait = 0.1
                if held and announce_at is not None:
                    wait = min(wait, max(0, announce_at - clock()))
                try:
                    line = await asyncio.wait_for(process.stdout.readline(), wait)
                except asyncio.TimeoutError:  # a long job: say what it is doing
                    if process.returncode is not None:
                        break
                    if not held or announce_at is None or clock() < announce_at:
                        continue
                    text, calls, raw = _split(held)
                    await say(text)
                    for call in calls:
                        if call != "complete":
                            await say(f"⚙️ {call}")
                    announce_at = None
                    # What is left to say if it turns out not to have run: the
                    # calls, as the text before and after them has been said.
                    held = "" if set(calls) == {"complete"} else raw
                    continue
                except ValueError:
                    errors.append("gptme stdout exceeded the output line limit")
                    _kill_group(process.pid, signal.SIGKILL)
                    break
                if not line:
                    break
                event = _parse_event(line)
                if not event:
                    continue  # tools print their output here too
                if event.get("role") == "system":
                    if held and "tool_call" in event.get("metadata", {}):
                        if announce_at is not None:  # quick, only say the text
                            await say(split_tool_calls(held)[0])
                        held = ""
                elif event.get("role") == "assistant":
                    await say(held)
                    content = THINKING.sub("", event.get("content") or "").strip()
                    text, calls = split_tool_calls(content)
                    if calls:
                        held, announce_at = content, clock() + ANNOUNCE_AFTER
                    else:
                        held = ""
                        await say(text)
            await reaper
            returncode = process.returncode
            try:
                await asyncio.wait_for(reader, 0.1)
            except asyncio.TimeoutError:
                pass  # a detached child can retain stderr after the agent exits
            if self._stops.get(key, 0) != stops:
                return
            if returncode:
                logger.error("gptme exited with %s: %s", returncode, list(errors))
                detail = errors[-1][:500] if errors else "no error message"
                await say(f"❌ gptme stopped with an error: {detail}")
                return
            if held:
                text, calls = split_tool_calls(held)
                await say(text if set(calls) == {"complete"} else held)
            if not said:
                await send("(Done, without anything to say.)")
        finally:
            # Also what outlived gptme, such as a command that ignores SIGTERM
            _kill_group(process.pid, signal.SIGKILL)
            reader.cancel()
            reaper.cancel()
            await asyncio.gather(reader, reaper, return_exceptions=True)
            try:
                await asyncio.wait_for(process.wait(), STOP_GRACE)
            except asyncio.TimeoutError:
                logger.warning("Output pipes stayed open after killing the agent group")
            # Process has no public close for pipes retained by a detached child.
            process._transport.close()  # type: ignore[attr-defined]
            del self._running[key]


def _parse_event(line: bytes) -> dict | None:
    if not line.startswith(b'{"type": "message"'):
        return None
    try:
        event: dict = json.loads(line)
    except ValueError:
        return None
    return event


def _signal_group(process: asyncio.subprocess.Process, signum: int) -> None:
    if process.returncode is None:
        _kill_group(process.pid, signum)


def _kill_group(pid: int, signum: int) -> None:
    try:
        os.killpg(pid, signum)
    except ProcessLookupError:
        pass
