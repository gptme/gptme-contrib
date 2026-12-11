"""Folded headers (Exchange/Outlook ``Message-ID:\\r\\n <id>``) must import addressable.

Regression for gptme/gptme-contrib#3089: the unfolded value kept its leading
space, so the stored filename started with `` <`` and read/archive/list could
not find the message that check-unreplied reported.
"""

from pathlib import Path

import pytest
from gptmail.lib import AgentEmail

MSG_ID = "<DM6PR11MB1234ABCD@DM6PR11MB1234.namprd11.prod.outlook.com>"


def _setup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[AgentEmail, Path, Path]:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("EMAIL_ALLOWLIST", "alice@example.com")
    monkeypatch.delenv("EMAIL_QUARANTINE_RECIPIENTS", raising=False)
    monkeypatch.delenv("AGENT_EMAIL_ALIASES", raising=False)
    inbox = tmp_path / "maildir" / "INBOX"
    sent = tmp_path / "maildir" / "Sent"
    for maildir in (inbox, sent):
        for subdir in ("new", "cur", "tmp"):
            (maildir / subdir).mkdir(parents=True)
    monkeypatch.setenv("MAILDIR_INBOX", str(inbox))
    monkeypatch.setenv("MAILDIR_SENT", str(sent))
    for folder in ("inbox", "sent", "archive", "drafts", "filters"):
        (tmp_path / "workspace" / "email" / folder).mkdir(parents=True)
    return AgentEmail(tmp_path / "workspace", "bob@example.com"), inbox, sent


def test_folded_message_id_and_subject_are_addressable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    agent, inbox, _ = _setup(tmp_path, monkeypatch)
    raw = (
        "From: Alice <alice@example.com>\r\nTo: bob@example.com\r\n"
        "Subject:\r\n Quarterly numbers\r\nDate: Mon, 01 Jan 2024 10:00:00 +0000\r\n"
        f"Message-ID:\r\n {MSG_ID}\r\n"
        "Content-Type: text/plain; charset=utf-8\r\n\r\nCan you send the numbers?\r\n"
    )
    (inbox / "new" / "1700000000.1.host").write_bytes(raw.encode())

    agent.sync_from_maildir("inbox")

    stored = [p.name for p in (agent.email_dir / "inbox").glob("*.md")]
    assert stored == ["DM6PR11MB1234ABCD_at_DM6PR11MB1234.namprd11.prod.outlook.com.md"]
    content = (agent.email_dir / "inbox" / stored[0]).read_text()
    assert "\nSubject: Quarterly numbers\n" in content

    unreplied = agent.get_unreplied_emails()
    assert [u.message_id for u in unreplied] == [MSG_ID]
    assert [(m[0], m[1]) for m in agent.list_messages("inbox")] == [(MSG_ID, "Quarterly numbers")]
    assert "Can you send the numbers?" in agent.read_message(MSG_ID)
    agent.archive(MSG_ID)
    assert (agent.email_dir / "archive" / stored[0]).exists()


def test_folded_in_reply_to_in_sent_marks_original_replied(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    agent, _, sent = _setup(tmp_path, monkeypatch)
    raw = (
        "From: bob@example.com\r\nTo: Alice <alice@example.com>\r\n"
        "Subject: Re: Quarterly numbers\r\nDate: Mon, 01 Jan 2024 11:00:00 +0000\r\n"
        "Message-ID: <reply-1@example.com>\r\n"
        f"In-Reply-To:\r\n {MSG_ID}\r\n"
        "Content-Type: text/plain; charset=utf-8\r\n\r\nHere they are.\r\n"
    )
    (sent / "new" / "1700000001.1.host").write_bytes(raw.encode())

    agent.sync_from_maildir("sent")

    content = (agent.email_dir / "sent" / "reply-1_at_example.com.md").read_text()
    assert f"\nIn-Reply-To: {MSG_ID}\n" in content
    state = agent.tracker.get_message_state("email", MSG_ID.strip("<>"))
    assert state is not None
