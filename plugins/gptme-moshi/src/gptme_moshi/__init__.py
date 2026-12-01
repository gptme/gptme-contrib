"""Moshi attention notifications for gptme."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

try:
    from gptme.plugins.plugin import GptmePlugin
except ModuleNotFoundError:

    @dataclass(frozen=True)
    class GptmePlugin:  # type: ignore[no-redef]  # pragma: no cover - old gptme
        """Compatibility shim for pre-unified-plugin gptme releases."""

        name: str
        register_hooks: Callable[[], None] | None = None


def _register_hooks() -> None:
    from .hooks import register

    register()


plugin = GptmePlugin(name="gptme_moshi", register_hooks=_register_hooks)

__all__ = ["plugin"]
