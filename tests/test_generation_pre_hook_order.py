"""Cross-plugin contract for the GENERATION_PRE tool-output shrinkers.

Collected by ``make test-unit`` after CI's ``uv sync --all-packages``. Imports
are required: missing gptme or either workspace plugin must not silently skip
this contract. No headroom-ai dependency or model calls are needed.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from gptme.hooks import HookRegistry, HookType, get_registry, set_registry
from gptme.message import Message

# The isolated mypy hook lacks workspace plugins; runtime imports stay required.
from headroom_compressor.hooks import compressor  # type: ignore[import-not-found]
from tooloutput_trimmer.hooks import (  # type: ignore[import-not-found]
    summarizer,
    trimmer,
)

EXPECTED = [
    ("tooloutput_trimmer.summarizer", 202),
    ("headroom_compressor.generation_pre", 201),
    ("tooloutput_trimmer.generation_pre", 200),
]


@pytest.fixture
def registry():
    old = get_registry()
    registry = HookRegistry()
    set_registry(registry)
    try:
        yield registry
    finally:
        set_registry(old)


@pytest.mark.parametrize(
    "modules",
    [
        (trimmer, summarizer, compressor),
        (compressor, trimmer, summarizer),
    ],
    ids=["trimmer-first", "headroom-first"],
)
def test_generation_pre_order_is_summarizer_headroom_trimmer(registry, modules):
    # Neither registration order matches execution order. Inspect the complete
    # fresh registry so a missing, renamed or duplicate hook cannot be hidden.
    for module in modules:
        module.register()
    hooks = registry.get_hooks(HookType.GENERATION_PRE)
    assert [(hook.name, hook.priority) for hook in hooks] == EXPECTED


def test_skip_markers_match_between_plugins():
    assert trimmer.HEADROOM_MARKER == compressor.COMPRESSED_MARKER


def test_trimmer_skips_headroom_output(monkeypatch):
    # Exercise the real producer's formatting; only the optional crusher is a
    # test double. Keep the compressed payload above the trimmer's size floor.
    raw = Message("system", "Ran command: `report`\n" + "x" * 5000)
    assert trimmer._is_tool_output_message(raw, max_output_chars=100, raw_prefixes=())
    result = SimpleNamespace(was_modified=True, strategy="test", compressed="x" * 500)
    crusher = SimpleNamespace(crush=Mock(return_value=result))
    monkeypatch.setattr(compressor, "_get_crusher", lambda: crusher)
    monkeypatch.setattr(
        compressor,
        "get_compressor_config",
        lambda: compressor.HeadroomCompressorConfig(enabled=True),
    )
    monkeypatch.setattr(compressor, "_compressed_count", 0)
    monkeypatch.setattr(compressor, "_total_savings", 0)
    monkeypatch.setattr(compressor.CostTracker, "get_session_costs", lambda: None)
    messages = [raw]
    list(compressor.generation_pre_hook(messages))
    crusher.crush.assert_called_once_with("x" * 5000)
    compressed = messages[0]
    assert compressed.content.startswith(trimmer.HEADROOM_MARKER)
    assert compressed.content.endswith("Ran command: `report`\n" + result.compressed)
    assert not trimmer._is_tool_output_message(
        compressed, max_output_chars=100, raw_prefixes=()
    )

    # Independently pin the marker guard: allow this prefix through the general
    # tool-output check so that check cannot hide a deleted marker exclusion.
    monkeypatch.setattr(
        trimmer,
        "TOOL_OUTPUT_PREFIXES",
        (*trimmer.TOOL_OUTPUT_PREFIXES, compressor.COMPRESSED_MARKER),
    )
    assert not trimmer._is_tool_output_message(
        compressed, max_output_chars=100, raw_prefixes=()
    )
    # Same message and prefix check, with only marker recognition disabled:
    # acceptance proves size, role, pinning and raw-prefix checks all pass.
    monkeypatch.setattr(trimmer, "HEADROOM_MARKER", "[unrecognized headroom marker")
    assert trimmer._is_tool_output_message(
        compressed, max_output_chars=100, raw_prefixes=()
    )
