"""Paths, models and the API key. All overridable by environment variables."""

from __future__ import annotations

import os
import sys
from pathlib import Path

if sys.version_info >= (3, 11):
    import tomllib
else:  # pragma: no cover
    import tomli as tomllib


def state_dir() -> Path:
    d = Path(
        os.environ.get("SESSION_ROUTER_STATE")
        or Path.home() / ".local" / "state" / "gptme-session-router"
    )
    d.mkdir(parents=True, exist_ok=True, mode=0o700)
    return d


ROUTER_MODEL = os.environ.get("SESSION_ROUTER_MODEL", "claude-sonnet-5-5")
CARD_MODEL = os.environ.get("SESSION_ROUTER_CARD_MODEL", "claude-haiku-5-5")
# Auto-send at or above this router confidence; below it, the user picks.
# Measured on replayed history: at >= 0.8 the router was right 49 of 50 times.
AUTO_SEND = float(os.environ.get("SESSION_ROUTER_AUTO_SEND", "0.8"))
# A session's summary is refreshed at most this often, and only after new turns.
CARD_DEBOUNCE_S = int(os.environ.get("SESSION_ROUTER_CARD_DEBOUNCE", "300"))
# How a new session is started: the request text is appended as its first prompt.
NEW_SESSION_CMD = os.environ.get(
    "SESSION_ROUTER_NEW_CMD", "claude --dangerously-skip-permissions"
)
NEW_SESSION_TMUX = os.environ.get("SESSION_ROUTER_NEW_TMUX_SESSION", "")
TERMINAL_BUNDLE = os.environ.get(
    "SESSION_ROUTER_TERMINAL_BUNDLE", "com.mitchellh.ghostty"
)

GPTME_CONFIGS = [
    Path.home() / ".config" / "gptme" / "config.local.toml",
    Path.home() / ".config" / "gptme" / "config.toml",
]


class MissingKey(RuntimeError):
    pass


def api_key() -> str:
    """The Anthropic API key: ``ANTHROPIC_API_KEY``, else gptme's config
    (``[env]`` table). Read in-process; never print or log it."""
    key = os.environ.get("ANTHROPIC_API_KEY")
    if key:
        return key
    for path in GPTME_CONFIGS:
        try:
            data = tomllib.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        key = (data.get("env") or {}).get("ANTHROPIC_API_KEY")
        if isinstance(key, str) and key:
            return key
    raise MissingKey("no ANTHROPIC_API_KEY in the environment or gptme config")
