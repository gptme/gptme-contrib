"""Example hook implementations demonstrating gptme hook system usage."""

import logging
from collections.abc import Generator
from pathlib import Path
from typing import TYPE_CHECKING

from gptme.hooks import HookType, register_hook
from gptme.message import Message

if TYPE_CHECKING:
    from gptme.hooks.types import ToolExecutePreData
    from gptme.logmanager import LogManager

logger = logging.getLogger(__name__)


def session_start_hook(
    logdir: Path,
    workspace: Path | None,
    initial_msgs: list[Message],
) -> Generator[Message, None, None]:
    """Hook that runs at session start.

    Demonstrates:
    - SESSION_START hook type
    - Accessing logdir, workspace, initial messages
    - Yielding system messages

    Args:
        logdir: Directory where conversation log is stored
        workspace: Optional workspace directory path
        initial_msgs: List of initial messages in the conversation
    """
    logger.info("Example hooks plugin: Session starting")

    # Generate a welcome message
    workspace_info = f" in workspace {workspace}" if workspace else ""
    yield Message(
        "system",
        f"🎯 Example hooks plugin loaded{workspace_info}!\n\n"
        f"This plugin demonstrates the gptme hook system.",
    )


def tool_pre_execute_hook(
    data: "ToolExecutePreData",
) -> Generator[Message, None, None]:
    """Hook that runs before any tool executes.

    Demonstrates:
    - TOOL_EXECUTE_PRE hook type (called with a single ToolExecutePreData)
    - Accessing tool information via data.tool_use
    - Validating, logging or denying tool usage

    Args:
        data: Carries .log, .workspace and .tool_use; call data.deny(reason)
            to prevent the tool from running.
    """
    tool_use = data.tool_use
    if tool_use is None:
        return
    logger.info(f"Example hooks plugin: Tool about to execute - {tool_use.tool}")

    # Example: Log tool usage
    yield Message("system", f"🔧 About to execute tool: {tool_use.tool}")

    # Example: You could add validation here. Read the command through
    # preview_content: tool-format calls carry it in kwargs and have no content.
    # if tool_use.tool == "shell" and "rm -rf" in (tool_use.preview_content or ""):
    #     data.deny("Dangerous command blocked!")  # prevents tool execution


def message_post_process_hook(
    manager: "LogManager",
) -> Generator[Message, None, None]:
    """Hook that runs after processing a message.

    Demonstrates:
    - TURN_POST hook type
    - Accessing conversation state via LogManager
    - Reacting to processed messages

    Args:
        manager: The conversation manager with log and workspace
    """
    if not manager.log.messages:
        return

    last_msg = manager.log.messages[-1]
    logger.info(
        f"Example hooks plugin: Processed {last_msg.role} message "
        f"({len(last_msg.content)} chars)"
    )

    # Example: Analytics or reactions
    # (In real plugin, you might send to analytics service)
    yield Message(
        "system",
        f"✅ Processed {last_msg.role} message ({len(last_msg.content)} chars)",
    )


def register() -> None:
    """Register all example hooks with gptme.

    This function is called automatically by gptme's plugin system
    when the plugin is loaded. It registers all hooks defined in this module.

    Hook registration includes:
    - name: Unique identifier (conventionally plugin_name.hook_name)
    - hook_type: When the hook should run (from HookType enum)
    - func: The hook function to call
    - priority: Execution order (higher runs first, default 0)
    """
    logger.info("Example hooks plugin: Registering hooks")

    # Register session start hook (priority 100 - runs early)
    register_hook(
        name="example_hooks.session_start",
        hook_type=HookType.SESSION_START,
        func=session_start_hook,
        priority=100,
    )

    # Register tool execute pre hook (default priority 0)
    register_hook(
        name="example_hooks.tool_pre_execute",
        hook_type=HookType.TOOL_EXECUTE_PRE,
        func=tool_pre_execute_hook,
        priority=0,
    )

    # Register turn post hook (priority -100 - runs late)
    register_hook(
        name="example_hooks.message_post_process",
        hook_type=HookType.TURN_POST,
        func=message_post_process_hook,
        priority=-100,
    )

    logger.info("Example hooks plugin: Registration complete")
