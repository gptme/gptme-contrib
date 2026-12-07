"""Regression tests for gptme/gptme-contrib#2850 (deeply nested frames)."""

from __future__ import annotations

from typing import Any

import pytest
from gptme_body_protocol import Command, decode_message, encode_message

DEPTH = 100_000


@pytest.mark.parametrize(
    "line",
    [
        b'{"a":' * DEPTH + b"1" + b"}" * DEPTH,
        b'{"a":' + b"[" * DEPTH + b"]" * DEPTH + b"}",
    ],
    ids=["nested-objects", "nested-lists"],
)
def test_decode_message_rejects_deep_nesting_with_value_error(line: bytes) -> None:
    """A malformed frame must raise ValueError, not RecursionError."""
    with pytest.raises(ValueError, match="nested too deeply"):
        decode_message(line)


def test_encode_message_rejects_deep_nesting_with_value_error() -> None:
    root: dict[str, Any] = {}
    node = root
    for _ in range(DEPTH):
        child: dict[str, Any] = {}
        node["a"] = child
        node = child
    cmd = Command("c", "k", "move", args=root)
    with pytest.raises(ValueError, match="nested too deeply"):
        encode_message(cmd)


def test_moderate_nesting_still_round_trips() -> None:
    line = b'{"type":"command_result","x":' + b"[" * 50 + b"]" * 50 + b"}"
    assert decode_message(line)["type"] == "command_result"
