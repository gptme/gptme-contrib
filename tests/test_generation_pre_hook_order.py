"""Cross-plugin contract for the GENERATION_PRE tool-output shrinkers.

Collected by ``make test-unit`` after CI's ``uv sync --all-packages``. Imports
are required: missing gptme or either workspace plugin must not silently skip
this contract. No headroom-ai dependency or model calls are needed.
"""

from __future__ import annotations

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


def test_trimmer_skips_headroom_output():
    # Positive control: this output is large enough and has a tool prefix, so
    # rejection below is not merely caused by length or an unrelated role.
    raw = Message("system", "Ran command: `report`\n" + "x" * 5000)
    assert trimmer._is_tool_output_message(raw, max_output_chars=100, raw_prefixes=())
    compressed = raw.replace(
        content=f"{compressor.COMPRESSED_MARKER} (orig=10000, savings=50%)]\n"
        + raw.content
    )
    assert not trimmer._is_tool_output_message(
        compressed, max_output_chars=100, raw_prefixes=()
    )
