"""Mail and message metadata stores are created owner-only."""

from __future__ import annotations

import logging
import os
import stat
from collections.abc import Iterator
from pathlib import Path

import pytest

from gptmail import watcher
from gptmail.lib import AgentEmail
from gptmail.transport.agent import AgentTransport


def _mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


@pytest.fixture(autouse=True)
def permissive_umask() -> Iterator[None]:
    old = os.umask(0o022)
    try:
        yield
    finally:
        os.umask(old)


def test_ensure_private_dir_creates_and_tightens(tmp_path: Path) -> None:
    from gptmail.communication_utils.private_io import ensure_private_dir

    leaf = tmp_path / "a" / "b" / "c"
    ensure_private_dir(leaf)
    for path in (tmp_path / "a", tmp_path / "a" / "b", leaf):
        assert _mode(path) == 0o700, path

    existing = tmp_path / "existing"
    existing.mkdir(mode=0o755)
    ensure_private_dir(existing)
    assert _mode(existing) == 0o700

    shared = tmp_path / "shared"
    shared.mkdir(mode=0o755)
    ensure_private_dir(shared, tighten_existing=False)
    assert _mode(shared) == 0o755


def test_agent_message_dirs_are_owner_only(tmp_path: Path) -> None:
    transport = AgentTransport(tmp_path / "messages", "alice")
    transport._ensure_dirs()
    assert _mode(transport.inbox) == 0o700
    assert _mode(transport.outbox) == 0o700
    assert _mode(tmp_path / "messages") == 0o700


def test_local_sent_record_is_owner_only(tmp_path: Path) -> None:
    for folder in ("inbox", "sent", "archive", "drafts", "filters"):
        (tmp_path / "email" / folder).mkdir(parents=True)
    agent = AgentEmail(str(tmp_path), "bob@gptme.org")
    sent = tmp_path / "email" / "sent" / "local.md"
    sent.write_text("From: bob@gptme.org\nTo: x@example.com\nSubject: s\n\nbody\n")
    agent._record_local_send(sent)
    agent._record_local_send(sent)
    record = tmp_path / "email" / ".local-sent"
    assert _mode(record) == 0o600
    assert len(record.read_text().splitlines()) == 2


def test_watcher_log_is_owner_only(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(watcher, "EMAIL_DIR", tmp_path / "email")
    root = logging.getLogger()
    before = list(root.handlers)
    try:
        watcher._setup_logging()
    finally:
        for handler in root.handlers[:]:
            if handler not in before:
                root.removeHandler(handler)
                handler.close()
    assert _mode(tmp_path / "email" / "watcher.log") == 0o600
