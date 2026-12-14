"""A Date with no zone (or ``-0000``) must not crash listing or drop mail in sync.

Regression for gptme/gptme-contrib#3088: ``parsedate_to_datetime`` returns a
naive datetime for those forms, which then got compared with aware ones.
"""

from datetime import timezone
from pathlib import Path

import pytest
from gptmail.lib import AgentEmail


def _setup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[AgentEmail, Path]:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("EMAIL_ALLOWLIST", "alice@example.com")
    monkeypatch.delenv("EMAIL_QUARANTINE_RECIPIENTS", raising=False)
    monkeypatch.delenv("AGENT_EMAIL_ALIASES", raising=False)
    inbox = tmp_path / "maildir" / "INBOX"
    for subdir in ("new", "cur", "tmp"):
        (inbox / subdir).mkdir(parents=True)
    monkeypatch.setenv("MAILDIR_INBOX", str(inbox))
    for folder in ("inbox", "sent", "archive", "drafts", "filters"):
        (tmp_path / "workspace" / "email" / folder).mkdir(parents=True)
    return AgentEmail(tmp_path / "workspace", "bob@example.com"), inbox


def _raw(msg_id: str, date: str, body: str) -> bytes:
    return (
        "From: Alice <alice@example.com>\r\nTo: bob@example.com\r\n"
        f"Subject: Status\r\nDate: {date}\r\nMessage-ID: <{msg_id}@example.com>\r\n"
        f"Content-Type: text/plain; charset=utf-8\r\n\r\n{body}\r\n"
    ).encode()


@pytest.mark.parametrize("date", ["Mon, 01 Jan 2024 10:00:00", "Mon, 01 Jan 2024 10:00:00 -0000"])
def test_zoneless_date_parses_as_utc(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, date: str
) -> None:
    agent, _ = _setup(tmp_path, monkeypatch)
    parsed = agent._parse_email_date(date)
    assert parsed.tzinfo is not None
    assert parsed.utcoffset() == timezone.utc.utcoffset(None)
    assert parsed.hour == 10


def test_zoneless_date_does_not_break_list_unreplied_or_sync(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    agent, inbox = _setup(tmp_path, monkeypatch)
    (inbox / "new" / "1").write_bytes(_raw("m1", "Mon, 01 Jan 2024 09:00:00 +0000", "first"))
    (inbox / "new" / "2").write_bytes(_raw("m2", "Mon, 01 Jan 2024 10:00:00 -0000", "second"))
    (inbox / "new" / "3").write_bytes(_raw("m3", "Mon, 01 Jan 2024 11:30:00 +0100", "third"))

    agent.sync_from_maildir("inbox")

    stored = sorted(p.name for p in (agent.email_dir / "inbox").glob("*.md"))
    assert stored == ["m1_at_example.com.md", "m2_at_example.com.md", "m3_at_example.com.md"]
    assert [m[0] for m in agent.list_messages("inbox")] == [
        "<m1@example.com>",  # 09:00 UTC
        "<m2@example.com>",  # 10:00, zone-less -0000 read as UTC
        "<m3@example.com>",  # 10:30 UTC
    ]
    assert len(agent.get_unreplied_emails()) == 3


def test_later_zoneless_mail_survives_sync_dedup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    agent, inbox = _setup(tmp_path, monkeypatch)
    (inbox / "new" / "1").write_bytes(_raw("m1", "Mon, 01 Jan 2024 10:00:00 +0100", "hello"))
    agent.sync_from_maildir("inbox")
    # Same sender and subject, so dedup compares this date with the stored one.
    (inbox / "new" / "2").write_bytes(_raw("m2", "Wed, 03 Jan 2024 10:00:00", "different"))

    AgentEmail(agent.workspace, "bob@example.com").sync_from_maildir("inbox")
    AgentEmail(agent.workspace, "bob@example.com").sync_from_maildir("inbox")

    assert (agent.email_dir / "inbox" / "m2_at_example.com.md").exists()
