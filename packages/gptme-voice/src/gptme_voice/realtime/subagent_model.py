"""Which model a fast voice subagent runs on."""

from __future__ import annotations

import logging
import os
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .tool_bridge import GptmeToolBridge

logger = logging.getLogger(__name__)


def fast_model(bridge: GptmeToolBridge, legacy_env_model: str | None) -> str | None:
    """``GPTME_VOICE_SUBAGENT_MODEL_FAST``, then the legacy setting, then the preset.

    The preset is an OpenRouter model, so with only an OpenAI key every fast
    subagent died with ``OPENROUTER_API_KEY not set``. Without that key, use
    gptme's default model, which picks a provider that has one.
    """
    preset = bridge.MODEL_FAST
    explicit = os.environ.get("GPTME_VOICE_SUBAGENT_MODEL_FAST") or legacy_env_model
    if explicit or not preset.startswith("openrouter/"):
        return explicit or preset
    if Path(bridge.gptme_path).name != "gptme" or _has_openrouter_key(bridge.workspace):
        return preset  # a custom wrapper may bring its own key
    logger.info(
        "No OPENROUTER_API_KEY: fast subagents use gptme's default model instead of "
        "%s (GPTME_VOICE_SUBAGENT_MODEL_FAST picks another)",
        preset,
    )
    return None


def _has_openrouter_key(workspace: str | None) -> bool:
    """As the subagent will see it: it also reads the workspace's ``[env]``."""
    try:
        from gptme.config import get_config, get_project_config

        if get_config().get_env("OPENROUTER_API_KEY"):
            return True
        project = get_project_config(Path(workspace), quiet=True) if workspace else None
    except Exception as exc:  # a broken gptme.toml must not end the call
        logger.warning("Could not read gptme config for %s: %s", workspace, exc)
        return False
    return bool(project and project.env.get("OPENROUTER_API_KEY"))
