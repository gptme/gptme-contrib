"""The watcher must open the email that owns a Message-ID, not one that cites it."""

from pathlib import Path

import pytest

from gptmail import watcher

ROOT_ID = "<root@example.com>"


@pytest.fixture
def inbox(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    inbox = tmp_path / "email" / "inbox"
    inbox.mkdir(parents=True)
    monkeypatch.setattr(watcher, "INBOX_DIR", inbox)
    return inbox


@pytest.mark.parametrize(
    "citing",
    [
        f"Message-ID: <reply@example.com>\nIn-Reply-To: {ROOT_ID}\n\nSure.",
        f"Message-ID: <reply@example.com>\nReferences: {ROOT_ID}\n\nSure.",
        f"Message-ID: <reply@example.com>\n\nQuoting:\nMessage-ID: {ROOT_ID}",
    ],
    ids=["in-reply-to", "references", "body-quote"],
)
def test_find_email_file_ignores_messages_citing_the_id(inbox: Path, citing: str) -> None:
    (inbox / "reply.md").write_text(citing)
    assert watcher.find_email_file(ROOT_ID) is None

    root = inbox / "root.md"
    root.write_text(f"Message-ID: {ROOT_ID}\nSubject: Hi\n\nHello.")
    assert watcher.find_email_file(ROOT_ID) == root


@pytest.mark.parametrize("message_id", ["<first@example.com>", "<second@example.com>"])
def test_find_email_file_matches_any_duplicate_message_id(inbox: Path, message_id: str) -> None:
    # AgentEmail._parse_headers lets the last duplicate win; HeaderParser.get
    # returns the first. The watcher must find the file by either (#3099).
    dup = inbox / "dup.md"
    dup.write_text(
        "Message-ID: <first@example.com>\nMessage-ID: <second@example.com>\nSubject: Hi\n\nHello."
    )
    assert watcher.find_email_file(message_id) == dup
