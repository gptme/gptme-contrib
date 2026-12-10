"""Exercise example hooks through gptme's dispatcher, not direct calls.

Direct calls can hide signature drift because the registry logs and swallows
hook errors instead of raising them to the caller.
"""

from collections.abc import Generator
from pathlib import Path
from unittest.mock import Mock

import pytest
from gptme.hooks import HookType, clear_hooks, get_hooks, trigger_hook
from gptme.hooks.types import ToolExecutePreData
from gptme.logmanager import Log
from gptme.message import Message
from gptme.tools.base import ToolUse
from gptme_example_hooks.hooks.example_hooks import register


@pytest.fixture(autouse=True)
def registered_hooks() -> Generator[None, None, None]:
    clear_hooks()
    register()
    yield
    clear_hooks()


def test_registers_three_example_hooks() -> None:
    names = {hook.name for hook_type in HookType for hook in get_hooks(hook_type)}
    assert {
        "example_hooks.session_start",
        "example_hooks.tool_pre_execute",
        "example_hooks.message_post_process",
    } <= names


def test_session_start_dispatch(tmp_path: Path) -> None:
    messages = list(trigger_hook(HookType.SESSION_START, tmp_path, tmp_path, []))
    assert any("Example hooks plugin loaded" in message.content for message in messages)


def test_tool_execute_pre_dispatch_with_data_object(tmp_path: Path) -> None:
    data = ToolExecutePreData(
        log=Log(), workspace=tmp_path, tool_use=ToolUse("shell", [], "echo test")
    )
    messages = list(trigger_hook(HookType.TOOL_EXECUTE_PRE, data))
    assert any(
        "About to execute tool: shell" in message.content for message in messages
    )


def test_tool_execute_pre_dispatch_without_tool(tmp_path: Path) -> None:
    data = ToolExecutePreData(log=Log(), workspace=tmp_path, tool_use=None)
    assert list(trigger_hook(HookType.TOOL_EXECUTE_PRE, data)) == []


def test_turn_post_dispatch() -> None:
    manager = Mock()
    manager.log.messages = [Message("user", "hi")]
    messages = list(trigger_hook(HookType.TURN_POST, manager))
    assert any(
        "Processed user message (2 chars)" in message.content for message in messages
    )
