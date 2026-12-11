"""Mail without a Subject or Date must stay visible.

Regression for gptme/gptme-contrib#3093: ``get_unreplied_emails`` skipped any
message with no or an empty Subject, and ``list_messages`` required both a
Subject and a Date line, so such mail vanished from ``list`` and never reached
check-unreplied.
"""

from datetime import timezone
from pathlib import Path

import pytest
from click.testing import CliRunner
from gptmail import cli as gptmail_cli
from gptmail.cli import cli
from gptmail.lib import AgentEmail


def _setup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[AgentEmail, Path]:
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
    return AgentEmail(tmp_path / "workspace", "bob@example.com"), inbox


def _mail(local: str, extra: str) -> bytes:
    return (
        "From: alice@example.com\nTo: bob@example.com\n"
        + extra
        + f"Message-ID: <{local}@example.com>\n\ncan you call me back?\n"
    ).encode()


def _drop_four(inbox: Path) -> None:
    (inbox / "new" / "1").write_bytes(_mail("nosubj", "Date: Mon, 01 Jan 2024 10:00:00 +0000\n"))
    (inbox / "new" / "2").write_bytes(
        _mail("emptysubj", "Date: Mon, 01 Jan 2024 11:00:00 +0000\nSubject:\n")
    )
    (inbox / "new" / "3").write_bytes(_mail("nodate", "Subject: hello\n"))
    (inbox / "new" / "4").write_bytes(
        _mail("normal", "Date: Mon, 01 Jan 2024 12:00:00 +0000\nSubject: normal\n")
    )


ALL_IDS = {
    "<nosubj@example.com>",
    "<emptysubj@example.com>",
    "<nodate@example.com>",
    "<normal@example.com>",
}


def test_missing_subject_or_date_is_listed_and_unreplied(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    agent, inbox = _setup(tmp_path, monkeypatch)
    _drop_four(inbox)
    agent.sync_from_maildir("inbox")
    assert len(list((agent.email_dir / "inbox").glob("*.md"))) == 4

    listed = agent.list_messages("inbox")
    assert {m[0] for m in listed} == ALL_IDS
    subjects = {m[0]: m[1] for m in listed}
    assert subjects["<nosubj@example.com>"] == ""
    assert subjects["<emptysubj@example.com>"] == ""
    assert subjects["<normal@example.com>"] == "normal"
    # A missing Date sorts first instead of hiding the message.
    assert listed[0][0] == "<nodate@example.com>"

    unreplied = AgentEmail(agent.workspace, "bob@example.com").get_unreplied_emails()
    assert {u.message_id for u in unreplied} == ALL_IDS
    by_id = {u.message_id: u for u in unreplied}
    assert by_id["<nosubj@example.com>"].subject == ""
    assert by_id["<emptysubj@example.com>"].subject == ""


def test_list_reads_header_block_not_body(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    agent, _inbox = _setup(tmp_path, monkeypatch)
    # No Subject/Date headers; the body quotes lines that look like them.
    (agent.email_dir / "inbox" / "quoted_at_example.com.md").write_text(
        "From: alice@example.com\nTo: bob@example.com\n"
        "Message-ID: <quoted@example.com>\n\n"
        "> Subject: forwarded thing\n> Date: Tue, 02 Jan 2024 10:00:00 +0000\n"
    )
    (agent.email_dir / "inbox" / "minus_at_example.com.md").write_text(
        "From: alice@example.com\nTo: bob@example.com\n"
        "Date: Wed, 03 Jan 2024 10:00:00 -0000\nSubject: naive date\n"
        "Message-ID: <minus@example.com>\n\nbody\n"
    )

    listed = agent.list_messages("inbox")

    assert [(m[0], m[1]) for m in listed] == [
        ("<quoted@example.com>", ""),
        ("<minus@example.com>", "naive date"),
    ]
    assert all(m[2].tzinfo is not None for m in listed)
    assert listed[1][2].astimezone(timezone.utc).day == 3


def test_cli_list_shows_placeholder_for_empty_subject(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    agent, inbox = _setup(tmp_path, monkeypatch)
    _drop_four(inbox)
    agent.sync_from_maildir("inbox")
    monkeypatch.setattr(gptmail_cli, "get_workspace_dir", lambda **_: agent.workspace)
    monkeypatch.setenv("AGENT_EMAIL", "bob@example.com")

    result = CliRunner().invoke(cli, ["list"])

    assert result.exit_code == 0, result.output
    assert result.output.count("(no subject)") == 2
    for message_id in ALL_IDS:
        assert message_id in result.output


@pytest.mark.parametrize("local", ["nosubj", "emptysubj"])
def test_cli_reply_accepts_missing_or_empty_subject(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, local: str
) -> None:
    agent, inbox = _setup(tmp_path, monkeypatch)
    _drop_four(inbox)
    agent.sync_from_maildir("inbox")
    monkeypatch.setattr(gptmail_cli, "get_workspace_dir", lambda **_: agent.workspace)
    monkeypatch.setenv("AGENT_EMAIL", "bob@example.com")
    message_id = f"<{local}@example.com>"

    result = CliRunner().invoke(cli, ["reply", message_id, "Sure, calling now."])

    assert result.exit_code == 0, result.output
    drafts = list((agent.email_dir / "drafts").glob("*.md"))
    assert len(drafts) == 1
    draft = drafts[0].read_text()
    assert "\nSubject: Re:\n" in draft
    assert f"\nIn-Reply-To: {message_id}\n" in draft
