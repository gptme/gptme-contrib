"""An impossible YAML date in one message must not abort a mailbox scan."""

from pathlib import Path

import pytest

from gptmail.transport.agent import (
    AgentTransport,
    meta_of,
    split_frontmatter,
    stamp_frontmatter_flags,
)

pytestmark = pytest.mark.usefixtures("clean_agent_scanner")

MESSAGE = """---
from: bob
to: alice
subject: hello
timestamp: 2026-02-30T10:00:00Z
---

body
"""


def test_split_frontmatter_keeps_impossible_date_as_written() -> None:
    meta, body = split_frontmatter(MESSAGE)
    assert meta is not None
    assert meta["subject"] == "hello"
    assert meta["timestamp"] == "2026-02-30T10:00:00Z"
    assert body == "body"


def test_inbox_scan_lists_message_with_impossible_date(tmp_path: Path) -> None:
    transport = AgentTransport(tmp_path / "messages", "alice")
    transport.inbox.mkdir(parents=True, exist_ok=True)
    path = transport.inbox / "bad-date.md"
    path.write_text(MESSAGE)

    assert [(name, subject) for name, subject, _ in transport.list_inbox()] == [
        ("bad-date.md", "hello")
    ]
    meta = meta_of(path)
    assert meta is not None and meta["from"] == "bob"


def test_stamp_flags_on_message_with_impossible_date() -> None:
    stamped = stamp_frontmatter_flags(MESSAGE, {"read": True})
    assert stamped is not None
    assert "timestamp: 2026-02-30T10:00:00Z\nread: true\n" in stamped


def test_unconstructible_tagged_value_is_invalid_frontmatter() -> None:
    content = "---\nsubject: !!int abc\n---\n\nbody\n"
    assert split_frontmatter(content) == (None, content)
    assert stamp_frontmatter_flags(content, {"read": True}) is None
