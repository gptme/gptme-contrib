"""Forward gptme attention events to the Moshi inbox via ``moshi-hook notify``.

Two events mean "the human is needed":

- ``turn.post``: the agent finished its turn and is waiting for the next prompt.
- ``turn.blocked``: a tool confirmation or elicitation is about to wait for the
  human (gptme >= the release containing gptme/gptme#5420). Registered only
  when the installed gptme defines it.

Notifications are one-way. This plugin never answers a confirmation; the
phone can only tell you to look at the terminal.

Gating (all must hold, unless ``GPTME_MOSHI_NOTIFY`` overrides):

- ``moshi-hook`` is on ``PATH``;
- the session runs inside tmux or zellij, so the phone has a pane to open;
- the chat is interactive (``turn.post`` only): a ``--non-interactive`` run
  has nobody waiting, and notifying on every headless turn floods the inbox.

``GPTME_MOSHI_NOTIFY=0`` disables the plugin; ``GPTME_MOSHI_NOTIFY=1`` skips
the multiplexer check (``moshi-hook`` must still be installed).

Delivery is fire-and-forget on a daemon thread with a timeout, and
``moshi-hook notify`` itself exits 0 when it cannot deliver, so a missing or
dead daemon never delays or breaks a session.
"""

from __future__ import annotations

import logging
import os
import shutil
import subprocess
import threading
from collections.abc import Generator
from pathlib import Path
from typing import TYPE_CHECKING, Any

from gptme.hooks import HookType, register_hook

if TYPE_CHECKING:
    from gptme.logmanager import LogManager
    from gptme.message import Message

logger = logging.getLogger(__name__)

ENV_TOGGLE = "GPTME_MOSHI_NOTIFY"
SOURCE = "gptme"
LABEL = "gptme"
MULTIPLEXER_ENV = ("TMUX", "ZELLIJ")
MAX_BODY_CHARS = 200
NOTIFY_TIMEOUT_S = 15.0

_FALSE = {"0", "false", "no", "off"}
_TRUE = {"1", "true", "yes", "on", "always"}


def _moshi_hook() -> str | None:
    """Return the ``moshi-hook`` binary if notifications are enabled here."""
    toggle = os.environ.get(ENV_TOGGLE, "").strip().lower()
    if toggle in _FALSE:
        return None
    binary = shutil.which("moshi-hook")
    if binary is None:
        return None
    if toggle in _TRUE:
        return binary
    if not any(os.environ.get(name) for name in MULTIPLEXER_ENV):
        return None
    return binary


def _interactive() -> bool:
    """Whether the current chat has a human waiting at the prompt.

    Defaults to True when the config is unavailable (e.g. server sessions),
    since a blocked prompt there still needs a human.
    """
    try:
        from gptme.config import get_config

        chat = get_config().chat
    except Exception:
        return True
    return True if chat is None else bool(chat.interactive)


def _clip(text: str, limit: int = MAX_BODY_CHARS) -> str:
    text = " ".join(text.split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _title(suffix: str) -> str:
    return f"{Path.cwd().name or 'gptme'}: {suffix}"


def _send(binary: str, title: str, body: str) -> None:
    args = [
        binary,
        "notify",
        "--source",
        SOURCE,
        "--label",
        LABEL,
        "--title",
        title,
        "--",
        body,
    ]

    def _run() -> None:
        try:
            subprocess.run(
                args,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=NOTIFY_TIMEOUT_S,
                check=False,
            )
        except Exception:
            logger.debug("moshi-hook notify failed", exc_info=True)

    try:
        threading.Thread(target=_run, daemon=True, name="moshi-notify").start()
    except Exception:
        logger.debug("could not start moshi notify thread", exc_info=True)


def _last_assistant_text(manager: LogManager) -> str:
    try:
        for msg in reversed(manager.log.messages):
            if msg.role == "assistant" and msg.content.strip():
                return msg.content
    except Exception:
        pass
    return ""


def on_turn_post(manager: LogManager, **_: Any) -> Generator[Message, None, None]:
    """Notify that the agent finished its turn and waits for the human."""
    binary = _moshi_hook()
    if binary is not None and _interactive():
        body = _clip(_last_assistant_text(manager)) or "Waiting for your input"
        _send(binary, _title("turn done"), body)
    yield from ()


def on_turn_blocked(data: Any) -> None:
    """Notify that a confirmation or elicitation waits for the human."""
    binary = _moshi_hook()
    if binary is None:
        return
    if data.kind == "confirmation":
        what = f"{data.tool} needs approval" if data.tool else "approval needed"
    else:
        what = "question for you"
    body = _clip(data.summary) or what
    _send(binary, _title(what), body)


def register() -> None:
    """Register the Moshi notification hooks with gptme."""
    register_hook(
        name="moshi.turn_post",
        hook_type=HookType.TURN_POST,
        func=on_turn_post,
        priority=-1000,
    )
    turn_blocked = getattr(HookType, "TURN_BLOCKED", None)
    if turn_blocked is None:
        logger.debug("gptme has no turn.blocked event; only turn.post notifies")
        return
    # The typed overload exists only in gptme releases that define the event.
    blocked_hook: Any = on_turn_blocked
    register_hook(
        name="moshi.turn_blocked",
        hook_type=turn_blocked,
        func=blocked_hook,
    )
