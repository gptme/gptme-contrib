"""Folder-mode registration: gptme imports ``tooloutput_trimmer.hooks`` and calls
its ``register()`` when the plugin is loaded through ``[plugins] paths``."""

from __future__ import annotations

import importlib
import sys
from pathlib import Path

from gptme.hooks import HookType
from gptme.hooks.registry import HookRegistry, get_registry, set_registry

_plugin_src = str(Path(__file__).parent.parent / "src")
if _plugin_src not in sys.path:
    sys.path.insert(0, _plugin_src)

EXPECTED = {"tooloutput_trimmer.generation_pre", "tooloutput_trimmer.summarizer"}


def _registered_names(registry: HookRegistry) -> set[str]:
    return {h.name for h in registry.get_hooks(HookType.GENERATION_PRE)}


def test_hooks_package_register_registers_trimmer_and_summarizer() -> None:
    # Same contract as gptme's folder loader:
    # __import__("tooloutput_trimmer.hooks", fromlist=["register"]).register()
    module = importlib.import_module("tooloutput_trimmer.hooks")
    assert callable(getattr(module, "register", None))

    old = get_registry()
    registry = HookRegistry()
    set_registry(registry)
    try:
        module.register()
        assert EXPECTED <= _registered_names(registry)
    finally:
        set_registry(old)


def test_entry_point_plugin_registers_the_same_hooks() -> None:
    from tooloutput_trimmer import plugin

    old = get_registry()
    registry = HookRegistry()
    set_registry(registry)
    try:
        assert plugin.register_hooks is not None
        plugin.register_hooks()
        assert EXPECTED <= _registered_names(registry)
    finally:
        set_registry(old)
