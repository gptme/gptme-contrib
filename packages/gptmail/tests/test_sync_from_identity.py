"""Maildir import must preserve the sender identity used for reply admission."""

from pathlib import Path

import pytest
from gptmail.lib import AgentEmail


@pytest.mark.parametrize(
    ("sender", "accepted"),
    [
        ("=?utf-8?q?erik=40example=2Ecom?=", False),
        ("erik@example.com <mallory@evil.example>", False),
        ('"erik@example.com" <mallory@evil.example>', False),
        ("erik@example.com", True),
        ("Erik J. Smith <erik@example.com>", True),
        ("Dr. Erik <erik@example.com>", True),
        ("<@relay.example:erik@example.com>", False),
        ("=?utf-8?q?Erik_Bj=C3=A4reholt?= <erik@example.com>", True),
        ("Erik <erik@example.com>\r\nFrom: mallory@evil.example", False),
        ('"mallory@evil.example\r\nFrom: " <erik@example.com>', False),
        ("erik@exam\r\n ple.com", False),
        ("Erik\r\n <erik@example.com>", True),
        ("Erik Bjäreholt <erik@example.com>", True),
        ('"Erik Bjäreholt" <erik@example.com>', True),
        ("Erik\r\n Bjäreholt <erik@example.com>", True),
        ("Ali\u200cReza <erik@example.com>", True),
        ("Name\u200dName <erik@example.com>", True),
        ("Erik\u00a0Smith <erik@example.com>", True),
        ("Erik\u202fSmith <erik@example.com>", True),
        ("Erik <erik@exämple.com>", False),
        ("Erik <eräk@example.com>", False),
        ("Erik Bjäreholt <mallory@evil.example>", False),
        ("Bjäreholt erik@example.com <mallory@evil.example>", False),
        ("Erik\u2028From: erik@example.com <mallory@evil.example>", False),
        ("Erik\u0085 <erik@example.com>", False),
        ("Erik\u2029 <erik@example.com>", False),
        ("Erik\x00 Bjäreholt <erik@example.com>", False),
        *[
            (f"Erik{chr(cp)} Bjäreholt <erik@example.com>", False)
            for cp in (0x202A, 0x202B, 0x202C, 0x202D, 0x202E, 0x2066, 0x2067, 0x2068, 0x2069)
        ],
    ],
)
def test_sync_admits_only_the_original_sender(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, sender: str, accepted: bool
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    non_ascii_mailbox = {
        "Erik <erik@exämple.com>": "erik@exämple.com",
        "Erik <eräk@example.com>": "eräk@example.com",
    }.get(sender)
    monkeypatch.setenv("EMAIL_ALLOWLIST", non_ascii_mailbox or "erik@example.com")
    monkeypatch.delenv("EMAIL_QUARANTINE_RECIPIENTS", raising=False)
    monkeypatch.delenv("AGENT_EMAIL_ALIASES", raising=False)
    maildir = tmp_path / "maildir"
    monkeypatch.setenv("MAILDIR_INBOX", str(maildir))
    for subdir in ("new", "cur", "tmp"):
        (maildir / subdir).mkdir(parents=True)
    for folder in ("inbox", "sent", "archive", "drafts", "filters"):
        (tmp_path / "workspace" / "email" / folder).mkdir(parents=True)
    raw = (
        f"From: {sender}\r\nTo: bob@example.com\r\n"
        "Authentication-Results: mx.example.net; spf=pass smtp.mailfrom=evil.example; "
        "dkim=pass header.d=evil.example; dmarc=none\r\n"
        "Date: Mon, 07 Dec 2026 01:00:00 +0000\r\nSubject: Lunch\r\n"
        "Message-ID: <identity@example.com>\r\nContent-Type: text/plain\r\n\r\nHello\r\n"
    )
    (maildir / "new" / "message").write_bytes(raw.encode())
    agent = AgentEmail(tmp_path / "workspace", "bob@example.com")

    agent.sync_from_maildir("inbox")

    stored = list((agent.email_dir / "inbox").glob("*.md"))
    assert len(stored) == 1  # Untrusted mail remains available for manual triage.
    if non_ascii_mailbox:
        assert "\nFrom: \n" in stored[0].read_text()
        assert "X-Original-From: " in stored[0].read_text()
    if sender in (
        "Erik J. Smith <erik@example.com>",
        "Dr. Erik <erik@example.com>",
        "Erik Bjäreholt <erik@example.com>",
    ):
        assert f"From: {sender}\n" in stored[0].read_text()
    candidates = agent.get_unreplied_emails()
    assert bool(candidates) is accepted
    if accepted:
        assert candidates[0].sender == "erik@example.com"


@pytest.mark.parametrize("fold", ["\r\n ", "\n ", "\r ", "\r\n\t", "\r\n  "])
def test_sync_unfolds_quoted_sender_without_adding_whitespace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fold: str
) -> None:
    whitespace = fold.lstrip("\r\n")
    mailbox = f'"erik{whitespace}smith"@example.com'
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("EMAIL_ALLOWLIST", mailbox)
    monkeypatch.delenv("EMAIL_QUARANTINE_RECIPIENTS", raising=False)
    monkeypatch.delenv("AGENT_EMAIL_ALIASES", raising=False)
    maildir = tmp_path / "maildir"
    monkeypatch.setenv("MAILDIR_INBOX", str(maildir))
    for subdir in ("new", "cur", "tmp"):
        (maildir / subdir).mkdir(parents=True)
    for folder in ("inbox", "sent", "archive", "drafts", "filters"):
        (tmp_path / "workspace" / "email" / folder).mkdir(parents=True)
    raw = (
        f'From: "erik{fold}smith"@example.com\r\nTo: bob@example.com\r\n'
        "Date: Mon, 07 Dec 2026 01:00:00 +0000\r\nSubject: Lunch\r\n"
        "Message-ID: <folded@example.com>\r\nContent-Type: text/plain\r\n\r\nHello\r\n"
    )
    (maildir / "new" / "message").write_bytes(raw.encode())
    agent = AgentEmail(tmp_path / "workspace", "bob@example.com")

    agent.sync_from_maildir("inbox")

    stored = list((agent.email_dir / "inbox").glob("*.md"))
    assert len(stored) == 1
    assert f"From: {mailbox}\n" in stored[0].read_text()
    candidates = agent.get_unreplied_emails()
    assert len(candidates) == 1
    assert candidates[0].sender == mailbox
