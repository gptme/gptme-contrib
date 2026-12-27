"""The Telegram and Discord bots: what they share, and a start of each bot.

The bot tests start the scripts as their READMEs say (``uv run`` with the
dependencies listed in the script), against ``chat_standin.py`` instead of the
real servers, with gptme's offline ``mock/echo`` model.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

import pytest

ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import agent_chat  # noqa: E402
from agent_chat import (  # noqa: E402
    AgentChats,
    build_prompt,
    refusal,
    split_message,
    split_tool_calls,
)


def test_split_message_keeps_everything_and_reopens_code():
    text = "intro\n```py\n" + "x = 1\n" * 100 + "```\nend " + "y" * 300
    parts = split_message(text, 200)
    assert all(len(part) <= 200 for part in parts)
    assert all(part.count("```") % 2 == 0 for part in parts)
    assert "".join(parts).count("x = 1") == 100
    assert "".join(parts).replace("```py", "").count("y") == 300
    one_line = "```" + "z" * 5000
    assert all(len(part) <= 100 for part in split_message(one_line, 100))


def test_split_tool_calls():
    content = (
        "Saving.\n````save a.md\n# t\n```python\nx = 1\n```\n````\n"
        "```shell\nls -la\n```\nAn example:\n```text\nhi\n```\n"
        '@read(call_1): {\n  "path": "a.md"\n}'
    )
    text, calls = split_tool_calls(content)
    assert calls == ["save: a.md", "shell: ls -la", "read: a.md"]
    assert text == "Saving.\nAn example:\n```text\nhi\n```"


def test_code_samples_next_to_a_call_stay_in_the_reply():
    sample = "Like this:\n```python\nx = 1\n```"
    assert split_tool_calls(f"{sample}\n```shell\npytest\n```") == (
        sample,
        ["shell: pytest"],
    )


def test_tool_languages_match_gptme_sessions():
    transcript = pytest.importorskip("gptme_sessions.transcript")
    assert agent_chat.TOOL_LANGS == transcript._KNOWN_TOOL_LANGS


def test_build_prompt_attaches_what_gptme_can_read(tmp_path: Path):
    prompt = build_prompt("/exit", [tmp_path / "a.png", tmp_path / "b.ogg"])
    assert prompt.startswith("Message: /exit\n")  # not run as a gptme command
    assert f"\n@{tmp_path / 'a.png'}" in prompt
    assert f"@{tmp_path / 'b.ogg'}" not in prompt
    assert str(tmp_path / "b.ogg") in prompt


def test_refusal_says_how_to_make_the_list(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv("TRUSTED_USERS", raising=False)
    assert "TRUSTED_USERS=7 to .env.telegram" in (refusal(7, ".env.telegram") or "")


def _fake_gptme(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, body: str) -> None:
    script = tmp_path / "gptme"
    script.write_text(
        f"#!{sys.executable}\nimport json, os, sys, time\n"
        "def say(role, content, **metadata):\n"
        "    print(json.dumps({'type': 'message', 'role': role,"
        " 'content': content, 'metadata': metadata}), flush=True)\n" + body
    )
    script.chmod(0o755)
    monkeypatch.setenv("GPTME_CMD", str(script))


def _ask(chats: AgentChats) -> list[str]:
    replies: list[str] = []

    async def send(text: str) -> None:
        replies.append(text)

    asyncio.run(chats.ask(1, "hi", send))
    return replies


def test_reply_says_what_runs_and_hides_the_call(tmp_path, monkeypatch):
    monkeypatch.setattr(agent_chat, "ANNOUNCE_AFTER", 0.2)
    _fake_gptme(
        tmp_path,
        monkeypatch,
        "say('assistant', '<think>hm</think>Looking.\\n```shell\\nls\\n```')\n"
        "print('raw tool output')\n"
        "time.sleep(1)\n"
        "say('system', 'ran', tool_call=0)\n"
        "say('assistant', 'Quick.\\n```shell\\npwd\\n```')\n"
        "say('system', 'ran', tool_call=0)\n"
        "say('assistant', 'Done. Try:\\n```bash\\nls\\n```')\n",
    )
    # Only a tool that takes a while is announced. The last block was never
    # run, so it is part of the answer.
    assert _ask(AgentChats("test", tmp_path)) == [
        "Looking.",
        "⚙️ shell: ls",
        "Quick.",
        "Done. Try:\n```bash\nls\n```",
    ]


@pytest.mark.parametrize(
    ("last", "replies"),
    [
        ("Bye.\\n```complete\\n```", ["Bye."]),
        # Announced too early: it never ran, so the chat gets the code as well
        ("Try:\\n```shell\\nls\\n```", ["Try:", "⚙️ shell: ls", "```shell\nls\n```"]),
        # Text on both sides of the call is said once, only the call is left
        (
            "Run:\\n```shell\\nls\\n```\\nThen I check.",
            ["Run:\nThen I check.", "⚙️ shell: ls", "```shell\nls\n```"],
        ),
        # A code sample is part of the answer, and nothing is running
        ("Try:\\n```bash\\nls\\n```", ["Try:\n```bash\nls\n```"]),
    ],
)
def test_nothing_is_said_twice_when_gptme_ends_slowly(
    tmp_path, monkeypatch, last, replies
):
    monkeypatch.setattr(agent_chat, "ANNOUNCE_AFTER", 0.2)
    _fake_gptme(tmp_path, monkeypatch, f"say('assistant', '{last}')\ntime.sleep(1)\n")
    assert _ask(AgentChats("test", tmp_path)) == replies


def test_a_failed_send_does_not_end_the_work(tmp_path, monkeypatch):
    _fake_gptme(
        tmp_path,
        monkeypatch,
        "say('assistant', 'first')\nsay('assistant', 'second')\n",
    )
    replies: list[str] = []

    async def send(text: str) -> None:
        if text == "first":
            raise ConnectionError("chat server away")
        replies.append(text)

    asyncio.run(AgentChats("test", tmp_path).ask(1, "hi", send))
    assert replies == ["second"]


def test_error_is_told(tmp_path, monkeypatch):
    _fake_gptme(tmp_path, monkeypatch, "sys.exit('no API key')\n")
    assert _ask(AgentChats("test", tmp_path)) == [
        "❌ gptme stopped with an error: no API key"
    ]


def test_agents_in_folders_of_one_name_keep_their_own_conversations(tmp_path: Path):
    first = AgentChats("telegram", tmp_path / "work" / "agent")
    second = AgentChats("telegram", tmp_path / "home" / "agent")
    assert first.conversation(5) != second.conversation(5)
    assert first.conversation(5) == AgentChats(
        "telegram", first.workspace
    ).conversation(5)


@pytest.mark.parametrize(
    ("text", "private", "reply_to_bot", "expected"),
    [
        ("hello", True, False, "hello"),  # a private chat is always for the bot
        ("hello", False, False, None),  # people talking in a group
        ("@B_bot what now?", False, False, "what now?"),
        ("what now @b_bot", False, False, "what now"),
        ("@b_bots is someone else", False, False, None),
        ("and then?", False, True, "and then?"),  # a reply to the bot
    ],
)
def test_telegram_answers_in_a_group_only_when_addressed(
    text, private, reply_to_bot, expected
):
    sys.path.insert(0, str(ROOT / "scripts" / "telegram"))
    from telegram_bot import for_the_bot  # type: ignore[import-not-found]

    assert for_the_bot(text, private, "b_bot", reply_to_bot) == expected


def test_clear_starts_another_conversation_and_stays_so(tmp_path: Path):
    chats = AgentChats("test", tmp_path)
    first = chats.conversation(-100)
    chats.clear(-100)
    assert AgentChats("test", tmp_path).conversation(-100) == f"{first}-1"
    assert chats.conversation(5) != chats.conversation(-100)


def test_stop_ends_the_running_answer_and_drops_the_waiting(tmp_path, monkeypatch):
    _fake_gptme(tmp_path, monkeypatch, "say('assistant', 'started')\ntime.sleep(60)\n")
    chats = AgentChats("test", tmp_path)
    replies: list[str] = []

    async def send(text: str) -> None:
        replies.append(text)

    async def run() -> None:
        first = asyncio.create_task(chats.ask(1, "one", send))
        second = asyncio.create_task(chats.ask(1, "two", send))
        while not replies:
            await asyncio.sleep(0.05)
        assert await chats.stop(1)
        await asyncio.wait_for(asyncio.gather(first, second), 15)

    asyncio.run(run())
    assert replies == ["started"]
    assert not chats.busy(1)


def test_stop_ends_a_command_that_outlives_gptme(tmp_path, monkeypatch):
    """gptme leaves on SIGTERM, its command ignores it and keeps the pipes."""
    seconds = f"400.{os.getpid()}"
    _fake_gptme(
        tmp_path,
        monkeypatch,
        "import signal, subprocess\n"
        "signal.signal(signal.SIGTERM, lambda *a: os._exit(0))\n"
        "subprocess.Popen(['sh', '-c', "
        f"\"trap '' TERM; echo ready > child-ready; exec sleep {seconds}\"])\n"
        "while not os.path.exists('child-ready'): time.sleep(0.01)\n"
        "say('assistant', 'started')\ntime.sleep(60)\n",
    )
    chats = AgentChats("test", tmp_path)
    replies: list[str] = []

    async def send(text: str) -> None:
        replies.append(text)

    async def run() -> None:
        first = asyncio.create_task(chats.ask(1, "one", send))
        while not replies:
            await asyncio.sleep(0.05)
        assert _sleeping(seconds)
        assert await chats.stop(1)
        await asyncio.wait_for(first, 15)

    asyncio.run(run())
    assert not _sleeping(seconds)
    assert not chats.busy(1)


def test_stop_does_not_send_buffered_replies(tmp_path, monkeypatch):
    monkeypatch.setattr(agent_chat, "STOP_GRACE", 0.1)
    _fake_gptme(
        tmp_path,
        monkeypatch,
        "say('assistant', 'first')\n"
        "say('assistant', 'second')\n"
        "say('assistant', 'third')\n"
        "open('events-written', 'w').close()\ntime.sleep(60)\n",
    )
    chats = AgentChats("test", tmp_path)
    replies: list[str] = []

    async def run() -> None:
        sending, resume = asyncio.Event(), asyncio.Event()

        async def send(text: str) -> None:
            replies.append(text)
            if text == "first":
                sending.set()
                await resume.wait()

        first = asyncio.create_task(chats.ask(1, "one", send))
        try:
            await asyncio.wait_for(sending.wait(), 2)

            async def buffered() -> None:
                while not (tmp_path / "events-written").exists():
                    await asyncio.sleep(0.01)

            await asyncio.wait_for(buffered(), 2)
            assert await chats.stop(1)
            resume.set()
            await asyncio.wait_for(asyncio.shield(first), 2)
        finally:
            resume.set()
            if process := chats._running.get("1"):
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            await asyncio.wait_for(asyncio.gather(first, return_exceptions=True), 2)

    asyncio.run(run())
    assert replies == ["first"]


@pytest.mark.parametrize(
    "content",
    [
        "XML example:\n```xml\n<think>example</think>\n```",
        "XML opening tag:\n```xml\n<think>\n```",
    ],
)
def test_literal_thinking_tags_in_examples_are_preserved(
    tmp_path, monkeypatch, content
):
    _fake_gptme(tmp_path, monkeypatch, f"say('assistant', {content!r})\n")
    assert _ask(AgentChats("test", tmp_path)) == [content]


@pytest.mark.parametrize("stream", ["stderr", "stdout"])
def test_oversized_output_is_reported_instead_of_hanging(tmp_path, monkeypatch, stream):
    monkeypatch.setattr(agent_chat, "LINE_LIMIT", 1024)
    _fake_gptme(
        tmp_path,
        monkeypatch,
        f"sys.{stream}.write('x' * 3072)\nsys.{stream}.flush()\ntime.sleep(60)\n",
    )
    chats = AgentChats("test", tmp_path)
    replies: list[str] = []

    async def send(text: str) -> None:
        replies.append(text)

    async def run() -> None:
        first = asyncio.create_task(chats.ask(1, "one", send))
        try:
            await asyncio.wait_for(asyncio.shield(first), 2)
        finally:
            if process := chats._running.get("1"):
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            await asyncio.wait_for(asyncio.gather(first, return_exceptions=True), 2)

    asyncio.run(run())
    assert any(stream in text.lower() and "limit" in text.lower() for text in replies)
    assert not chats.busy(1)


@pytest.mark.parametrize("ending", ["cancel", "stop", "normal_exit"])
@pytest.mark.parametrize("output", ["inherited", "stderr_only"])
def test_detached_child_does_not_keep_chat_busy(tmp_path, monkeypatch, ending, output):
    monkeypatch.setattr(agent_chat, "STOP_GRACE", 0.1)
    seconds = f"550.{os.getpid()}"
    _fake_gptme(
        tmp_path,
        monkeypatch,
        "import subprocess\n"
        "child = subprocess.Popen(['sh', '-c', "
        f'"echo ready > child-ready; exec sleep {seconds}"], start_new_session=True, '
        f"stdout={'subprocess.DEVNULL' if output == 'stderr_only' else 'None'})\n"
        "open('child-pid', 'w').write(str(child.pid))\n"
        "while not os.path.exists('child-ready'): time.sleep(0.01)\n"
        "say('assistant', 'started')\n"
        "while not os.path.exists('exit-parent'): time.sleep(0.01)\n",
    )
    chats = AgentChats("test", tmp_path)
    replies: list[str] = []

    async def send(text: str) -> None:
        replies.append(text)

    async def run() -> None:
        first = asyncio.create_task(chats.ask(1, "one", send))
        try:

            async def started() -> None:
                while not replies:
                    await asyncio.sleep(0.01)

            await asyncio.wait_for(started(), 2)
            assert _sleeping(seconds)
            if ending == "cancel":
                first.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await asyncio.wait_for(asyncio.shield(first), 2)
            else:
                if ending == "stop":
                    await chats.stop(1)
                else:
                    (tmp_path / "exit-parent").touch()
                await asyncio.wait_for(asyncio.shield(first), 2)
            assert not chats.busy(1)
        finally:
            groups = []
            if process := chats._running.get("1"):
                groups.append(process.pid)
            if (pid_file := tmp_path / "child-pid").exists():
                groups.append(int(pid_file.read_text()))
            for group in groups:
                try:
                    os.killpg(group, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            await asyncio.wait_for(asyncio.gather(first, return_exceptions=True), 2)

    asyncio.run(run())
    assert not _sleeping(seconds)


@pytest.mark.parametrize("ending", ["normal_exit", "kill_all"])
def test_normal_exit_and_shutdown_end_descendants(tmp_path, monkeypatch, ending):
    """An inherited output pipe must not keep the chat busy after shutdown."""
    monkeypatch.setattr(agent_chat, "STOP_GRACE", 0.1)
    seconds = f"500.{os.getpid()}"
    _fake_gptme(
        tmp_path,
        monkeypatch,
        "import signal, subprocess\n"
        "signal.signal(signal.SIGTERM, lambda *a: os._exit(0))\n"
        "subprocess.Popen(['sh', '-c', "
        f"\"trap '' TERM; echo ready > child-ready; exec sleep {seconds}\"])\n"
        "while not os.path.exists('child-ready'): time.sleep(0.01)\n"
        "say('assistant', 'started')\n"
        "while not os.path.exists('exit-parent'): time.sleep(0.01)\n",
    )
    chats = AgentChats("test", tmp_path)
    replies: list[str] = []

    async def send(text: str) -> None:
        replies.append(text)

    async def run() -> None:
        first = asyncio.create_task(chats.ask(1, "one", send))
        group: int | None = None
        try:

            async def started() -> None:
                while not replies:
                    await asyncio.sleep(0.01)

            await asyncio.wait_for(started(), 2)
            group = chats._running["1"].pid
            assert _sleeping(seconds)
            if ending == "normal_exit":
                (tmp_path / "exit-parent").touch()
            else:
                chats.kill_all()
            await asyncio.wait_for(asyncio.shield(first), 2)
            assert not _sleeping(seconds)
            assert not chats.busy(1)
        finally:
            # The regression must leave no sleeper behind even before the fix.
            process = chats._running.get("1")
            group = group or (process.pid if process else None)
            if group is not None:
                try:
                    os.killpg(group, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            await asyncio.wait_for(asyncio.gather(first, return_exceptions=True), 2)

    asyncio.run(run())
    assert replies == ["started"]


def test_stop_while_gptme_is_being_started(tmp_path, monkeypatch):
    """The process isn't known yet, but "Stopped" must be true."""
    _fake_gptme(tmp_path, monkeypatch, "time.sleep(1)\nopen('worked', 'w').close()\n")
    chats = AgentChats("test", tmp_path)
    start = asyncio.create_subprocess_exec

    async def stopped_meanwhile(*args, **kwargs):
        process = await start(*args, **kwargs)
        assert await chats.stop(1)
        return process

    monkeypatch.setattr(asyncio, "create_subprocess_exec", stopped_meanwhile)
    assert _ask(chats) == []
    time.sleep(1.5)
    assert not (tmp_path / "worked").exists()
    assert not chats.busy(1)


SITECUSTOMIZE = """
import os

url = os.environ.get("CHAT_STANDIN")
if url:
    try:
        from telegram.ext import ApplicationBuilder

        init = ApplicationBuilder.__init__

        def patched(self):
            init(self)
            self._base_url = url + "/bot"
            self._base_file_url = url + "/file/bot"

        ApplicationBuilder.__init__ = patched
    except ImportError:
        pass
    try:
        import discord.gateway
        import discord.http
        import yarl

        discord.http.Route.BASE = url + "/api/v10"
        discord.gateway.DiscordWebSocket.DEFAULT_GATEWAY = yarl.URL(
            url.replace("http", "ws") + "/gateway"
        )
    except ImportError:
        pass
"""


def _sleeping(seconds: str) -> bool:
    command = ["pgrep", "-f", f"^sleep {seconds}$"]
    return subprocess.run(command, capture_output=True).returncode == 0


def _wait_until(condition, complaint: str) -> None:
    end = time.time() + 30
    while not condition():
        assert time.time() < end, complaint
        time.sleep(0.2)


class Bot:
    def __init__(self, app: str, tmp_path: Path, url: str):
        self.app, self.url, self.seen = app, url, 0
        self.workspace = tmp_path / "agent"
        self.workspace.mkdir()
        (self.workspace / "gptme.toml").write_text('[agent]\nname = "Walker"\n')
        (self.workspace / f".env.{app}").write_text(
            f"{app.upper()}_TOKEN=123:fake\nMODEL=mock/echo\nTRUSTED_USERS=42\n"
        )
        (tmp_path / "sitecustomize.py").write_text(SITECUSTOMIZE)
        self.log = tmp_path / "bot.log"
        self.data = tmp_path / "data"
        self.env = {
            k: v
            for k, v in os.environ.items()
            if not k.startswith(("GPTME_", "OTLP_", "OTEL_"))
            and k
            not in (
                "MODEL",
                "TRUSTED_USERS",
                "AGENT_WORKSPACE",
                "VIRTUAL_ENV",
                "CLAUDE_CONFIG_DIR",
                "CODEX_HOME",
            )
        } | {
            "HOME": str(tmp_path / "home"),
            "UV_CACHE_DIR": os.environ.get(
                "UV_CACHE_DIR", str(Path.home() / ".cache" / "uv")
            ),
            "PYTHONPATH": str(tmp_path),
            "CHAT_STANDIN": url,
            "XDG_CONFIG_HOME": str(tmp_path / "config"),
            "XDG_DATA_HOME": str(self.data),
            # mock/echo has no vision, so gptme would ask it to go over every
            # answer about a photo once more, and it would echo the photo twice
            "GPTME_CHECK_CLAIMS": "0",
        }
        self.process: subprocess.Popen | None = None

    def start(self) -> None:
        script = ROOT / "scripts" / self.app / f"{self.app}_bot.py"
        with self.log.open("a") as log:
            self.process = subprocess.Popen(
                ["uv", "run", str(script)],
                cwd=self.workspace,
                env=self.env,
                stdout=log,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )

    def stop(self) -> None:
        if self.process and self.process.poll() is None:
            os.killpg(self.process.pid, signal.SIGINT)
            try:
                self.process.wait(20)
            except subprocess.TimeoutExpired:
                os.killpg(self.process.pid, signal.SIGKILL)
                self.process.wait()  # or the next message goes to the old bot
            self.process = None

    def say(self, **message) -> None:
        body = json.dumps({"app": self.app, **message}).encode()
        headers = {"Content-Type": "application/json"}
        request = urllib.request.Request(f"{self.url}/inject", body, headers)
        urllib.request.urlopen(request).close()

    def expect(self, fragment: str, timeout: float = 240) -> str:
        """Wait for a reply that contains ``fragment``."""
        end = time.time() + timeout
        while time.time() < end:
            with urllib.request.urlopen(f"{self.url}/sent") as response:
                replies = json.load(response)
            for number in range(self.seen, len(replies)):
                if fragment in replies[number]:
                    self.seen = number + 1
                    return str(replies[number])
            assert self.process and self.process.poll() is None, self.log.read_text()
            time.sleep(0.2)
        raise AssertionError(f"no {fragment!r} in {replies}\n{self.log.read_text()}")


@pytest.fixture
def standin():
    process = subprocess.Popen(
        ["uv", "run", str(ROOT / "tests" / "chat_standin.py")],
        stdout=subprocess.PIPE,
        text=True,
    )
    assert process.stdout
    yield f"http://127.0.0.1:{int(process.stdout.readline())}"
    process.terminate()
    process.wait(20)


@pytest.mark.skipif(not shutil.which("uv"), reason="needs uv")
@pytest.mark.parametrize("app", ["telegram", "discord"])
def test_bot_answers_and_remembers_after_a_restart(app, tmp_path, standin):
    bot = Bot(app, tmp_path, standin)
    bot.start()
    try:
        bot.say(text="the word is marmalade")
        bot.expect("Echo: the word is marmalade")
        bot.say(text="look", photo=True)
        assert f"logs_{app}/files/42/" in bot.expect("Echo: look")
        bot.say(text="let me in", user=7)
        bot.expect("not on my list")

        # In the order they came, though the chat server is slow to take a notice
        for word in ("one", "two", "three"):
            bot.say(text=f"number {word}")
        for word in ("one", "two", "three"):
            bot.expect(f"Echo: number {word}", timeout=40)

        # A long job says what it is doing, and /stop ends it.
        seconds = f"300.{os.getpid()}{len(app)}"  # to find this very process
        bot.say(text=f"run it\n```shell\ntrap '' TERM\nsleep {seconds}\n```")
        bot.expect("⚙️ shell: trap '' TERM")
        _wait_until(lambda: _sleeping(seconds), "the command never started")
        bot.say(text="/stop" if app == "telegram" else "!stop")
        bot.expect("Stopped", timeout=30)
        _wait_until(lambda: not _sleeping(seconds), "the command outlived /stop")

        bot.stop()
        bot.start()
        bot.say(text="still there?")
        bot.expect("Echo: still there?")
    finally:
        bot.stop()

    (conversation,) = bot.data.glob("gptme/logs/*/conversation.jsonl")
    assert re.fullmatch(rf"{app}-agent-[0-9a-f]{{6}}-42", conversation.parent.name)
    log = conversation.read_text()
    assert "marmalade" in log and "still there?" in log


@pytest.mark.skipif(not shutil.which("uv"), reason="needs uv")
def test_telegram_album_is_one_message_with_all_its_photos(tmp_path, standin):
    bot = Bot("telegram", tmp_path, standin)
    bot.start()
    try:
        # As Telegram delivers it: one update per photo, only the first with
        # the caption, all with the same media_group_id.
        bot.say(text="both photos", photo=True, album="a1")
        bot.say(text="", photo=True, album="a1")
        bot.say(text="compare them")  # while the album is still being collected
        reply = bot.expect("Echo: both photos")
        assert reply.count("logs_telegram/files/42/") == 2
        bot.expect("Echo: compare them")
        # /stop while an album is still being collected ends it
        bot.say(text="never answered", photo=True, album="a2")
        bot.say(text="/stop")
        bot.expect("Stopped", timeout=30)
        time.sleep(3)  # a second run for the second photo would show
        with urllib.request.urlopen(f"{standin}/sent") as response:
            replies = json.load(response)
    finally:
        bot.stop()
    # The album is answered first, once; the follow-up waits for its turn
    answers = [r for r in replies if r.startswith("Echo:")]
    assert answers[0] == reply and answers[1].startswith("Echo: compare them")
    assert len(answers) == 2  # not "never answered"
