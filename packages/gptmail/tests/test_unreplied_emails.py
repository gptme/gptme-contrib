"""Tests for unreplied email discovery ordering."""

import base64
from datetime import datetime, timezone
from email._parseaddr import AddressList
from pathlib import Path

import pytest
from click.testing import CliRunner

import gptmail.cli as gptmail_cli
from gptmail.lib import (
    AgentEmail,
    UnrepliedEmail,
    inbound_recipient_role,
    quarantined_recipient_hit,
)


@pytest.fixture
def agent(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AgentEmail:
    """Create a minimal AgentEmail with an explicit allowlist."""
    email_dir = tmp_path / "email"
    for subdir in ["inbox", "sent", "archive", "drafts", "filters"]:
        (email_dir / subdir).mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("EMAIL_ALLOWLIST", "friend@example.com")
    return AgentEmail(str(tmp_path), "test@example.com")


def _write_email(
    path: Path,
    *,
    message_id: str,
    subject: str,
    sender: str,
    recipient: str,
    date: datetime,
) -> None:
    path.write_text(
        "\n".join(
            [
                f"Message-ID: {message_id}",
                f"From: Friend <{sender}>",
                f"To: {recipient}",
                f"Date: {date.strftime('%a, %d %b %Y %H:%M:%S %z')}",
                f"Subject: {subject}",
                "",
                "Body",
            ]
        ),
        encoding="utf-8",
    )


def _write_email_with_raw_date(
    path: Path,
    *,
    message_id: str,
    subject: str,
    sender: str,
    recipient: str,
    date_header: str | None,
    in_reply_to: str | None = None,
) -> None:
    lines = [
        f"Message-ID: {message_id}",
        f"From: Friend <{sender}>",
        f"To: {recipient}",
    ]
    if date_header is not None:
        lines.append(f"Date: {date_header}")
    if in_reply_to is not None:
        lines.append(f"In-Reply-To: {in_reply_to}")
    lines.extend(
        [
            f"Subject: {subject}",
            "",
            "Body",
        ]
    )
    path.write_text("\n".join(lines), encoding="utf-8")


def _write_maildir_email(
    path: Path,
    *,
    message_id: str,
    subject: str,
    to: str,
    cc: str | None = None,
    bcc: str | None = None,
    delivered_to: str | None = None,
    from_header: str = "Friend <friend@example.com>",
    extra_headers: list[str] | None = None,
    body: str = "Body",
) -> None:
    lines = [
        f"From: {from_header}",
        f"To: {to}",
    ]
    if cc is not None:
        lines.append(f"Cc: {cc}")
    if bcc is not None:
        lines.append(f"Bcc: {bcc}")
    if delivered_to is not None:
        lines.append(f"Delivered-To: {delivered_to}")
    if extra_headers:
        lines.extend(extra_headers)
    lines.extend(
        [
            "Date: Tue, 08 Sep 2026 16:00:00 +0000",
            f"Subject: {subject}",
            f"Message-ID: {message_id}",
            "Content-Type: text/plain; charset=utf-8",
            "",
            body,
        ]
    )
    path.write_text("\n".join(lines), encoding="utf-8")


def test_get_unreplied_emails_sorts_oldest_first(
    agent: AgentEmail,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    inbox = agent.email_dir / "inbox"
    older = inbox / "z-older.md"
    newer = inbox / "a-newer.md"

    _write_email(
        older,
        message_id="<older@example.com>",
        subject="Older",
        sender="friend@example.com",
        recipient="test@example.com",
        date=datetime(2026, 5, 16, 9, 0, tzinfo=timezone.utc),
    )
    _write_email(
        newer,
        message_id="<newer@example.com>",
        subject="Newer",
        sender="friend@example.com",
        recipient="test@example.com",
        date=datetime(2026, 5, 16, 10, 0, tzinfo=timezone.utc),
    )

    original_glob = Path.glob

    def reversed_inbox_glob(self: Path, pattern: str):
        if self == inbox and pattern == "*.md":
            return iter([newer, older])
        return original_glob(self, pattern)

    monkeypatch.setattr(Path, "glob", reversed_inbox_glob)

    unreplied = agent.get_unreplied_emails()

    assert [entry.message_id for entry in unreplied] == [
        "<older@example.com>",
        "<newer@example.com>",
    ]
    assert [entry.folder for entry in unreplied] == ["inbox", "inbox"]


def test_get_unreplied_emails_treats_missing_and_malformed_dates_as_oldest(
    agent: AgentEmail,
) -> None:
    inbox = agent.email_dir / "inbox"

    _write_email_with_raw_date(
        inbox / "b-missing-date.md",
        message_id="<missing@example.com>",
        subject="Missing date",
        sender="friend@example.com",
        recipient="test@example.com",
        date_header=None,
    )
    _write_email_with_raw_date(
        inbox / "a-malformed-date.md",
        message_id="<malformed@example.com>",
        subject="Malformed date",
        sender="friend@example.com",
        recipient="test@example.com",
        date_header="definitely not a real date",
    )
    _write_email(
        inbox / "c-valid-date.md",
        message_id="<valid@example.com>",
        subject="Valid date",
        sender="friend@example.com",
        recipient="test@example.com",
        date=datetime(2026, 5, 16, 10, 0, tzinfo=timezone.utc),
    )

    unreplied = agent.get_unreplied_emails()

    assert [entry.message_id for entry in unreplied] == [
        "<malformed@example.com>",
        "<missing@example.com>",
        "<valid@example.com>",
    ]


def test_get_unreplied_emails_returns_typed_records(agent: AgentEmail) -> None:
    archive = agent.email_dir / "archive"
    expected_date = datetime(2026, 5, 16, 11, 0, tzinfo=timezone.utc)

    _write_email(
        archive / "typed-record.md",
        message_id="<typed@example.com>",
        subject="Typed record",
        sender="friend@example.com",
        recipient="test@example.com",
        date=expected_date,
    )

    unreplied = agent.get_unreplied_emails(folders=["archive"])

    assert unreplied == [
        UnrepliedEmail(
            message_id="<typed@example.com>",
            subject="Typed record",
            sender="friend@example.com",
            date=expected_date,
            folder="archive",
            path=archive / "typed-record.md",
        )
    ]


def test_get_unreplied_emails_accepts_agent_email_aliases(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    email_dir = tmp_path / "email"
    for subdir in ["inbox", "sent", "archive", "drafts", "filters"]:
        (email_dir / subdir).mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("EMAIL_ALLOWLIST", "friend@example.com")
    monkeypatch.setenv("AGENT_EMAIL_ALIASES", "alias@example.com")
    agent = AgentEmail(str(tmp_path), "test@example.com")

    _write_email(
        email_dir / "inbox" / "alias-recipient.md",
        message_id="<alias@example.com>",
        subject="Alias recipient",
        sender="friend@example.com",
        recipient="Bob <alias@example.com>",
        date=datetime(2026, 5, 16, 11, 30, tzinfo=timezone.utc),
    )
    _write_email(
        email_dir / "inbox" / "other-recipient.md",
        message_id="<other@example.com>",
        subject="Other recipient",
        sender="friend@example.com",
        recipient="other@example.com",
        date=datetime(2026, 5, 16, 11, 31, tzinfo=timezone.utc),
    )

    unreplied = agent.get_unreplied_emails()

    assert [entry.message_id for entry in unreplied] == ["<alias@example.com>"]


def test_process_unreplied_emails_keeps_legacy_callback_contract(agent: AgentEmail) -> None:
    inbox = agent.email_dir / "inbox"
    expected_date = datetime(2026, 5, 16, 12, 0, tzinfo=timezone.utc)

    _write_email(
        inbox / "legacy-callback.md",
        message_id="<legacy@example.com>",
        subject="Legacy callback",
        sender="friend@example.com",
        recipient="test@example.com",
        date=expected_date,
    )

    seen: list[tuple[str, str, str]] = []

    def callback(message_id: str, subject: str, sender: str) -> None:
        seen.append((message_id, subject, sender))

    processed = agent.process_unreplied_emails(callback)

    assert processed == 1
    assert seen == [("<legacy@example.com>", "Legacy callback", "friend@example.com")]


def test_process_unreplied_emails_exposes_optional_metadata(agent: AgentEmail) -> None:
    archive = agent.email_dir / "archive"
    expected_date = datetime(2026, 5, 16, 13, 0, tzinfo=timezone.utc)

    _write_email(
        archive / "metadata-callback.md",
        message_id="<metadata@example.com>",
        subject="Metadata callback",
        sender="friend@example.com",
        recipient="test@example.com",
        date=expected_date,
    )

    seen: list[tuple[str, datetime, str, UnrepliedEmail]] = []

    def callback(
        message_id: str,
        subject: str,
        sender: str,
        *,
        date: datetime,
        folder: str,
        email_item: UnrepliedEmail,
    ) -> None:
        assert message_id == "<metadata@example.com>"
        assert subject == "Metadata callback"
        assert sender == "friend@example.com"
        seen.append((message_id, date, folder, email_item))

    processed = agent.process_unreplied_emails(callback, folders=["archive"])

    assert processed == 1
    assert seen == [
        (
            "<metadata@example.com>",
            expected_date,
            "archive",
            UnrepliedEmail(
                message_id="<metadata@example.com>",
                subject="Metadata callback",
                sender="friend@example.com",
                date=expected_date,
                folder="archive",
                path=archive / "metadata-callback.md",
            ),
        )
    ]


def test_list_messages_ranks_malformed_dates_oldest(agent: AgentEmail) -> None:
    inbox = agent.email_dir / "inbox"

    _write_email(
        inbox / "valid-date.md",
        message_id="<valid@example.com>",
        subject="Valid date",
        sender="friend@example.com",
        recipient="test@example.com",
        date=datetime(2000, 1, 1, 10, 0, tzinfo=timezone.utc),
    )
    _write_email_with_raw_date(
        inbox / "malformed-date.md",
        message_id="<malformed@example.com>",
        subject="Malformed date",
        sender="friend@example.com",
        recipient="test@example.com",
        date_header="definitely not a real date",
    )

    messages = agent.list_messages("inbox")

    assert [message_id for message_id, _, _ in messages] == [
        "<malformed@example.com>",
        "<valid@example.com>",
    ]


def test_get_thread_messages_keeps_malformed_date_reply_after_parent(agent: AgentEmail) -> None:
    inbox = agent.email_dir / "inbox"
    sent = agent.email_dir / "sent"

    root_id = "<root@example.com>"
    reply_id = "<reply@example.com>"

    _write_email(
        inbox / agent._format_filename(root_id),
        message_id=root_id,
        subject="Root message",
        sender="friend@example.com",
        recipient="test@example.com",
        date=datetime(2000, 1, 1, 10, 0, tzinfo=timezone.utc),
    )
    _write_email_with_raw_date(
        sent / agent._format_filename(reply_id),
        message_id=reply_id,
        subject="Reply message",
        sender="test@example.com",
        recipient="friend@example.com",
        date_header="definitely not a real date",
        in_reply_to=root_id,
    )

    thread_messages = agent.get_thread_messages(root_id)

    assert [message["id"] for message in thread_messages] == [root_id, reply_id]


def test_inbound_recipient_role_ignores_body_to_line() -> None:
    headers = {
        "To": "other@example.com",
        "From": "Friend <friend@example.com>",
    }
    assert inbound_recipient_role(headers, ("test@example.com",)) is None


def test_maildir_sync_preserves_envelope_for_stripped_bcc(
    agent: AgentEmail, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Gmail strips Bcc; Delivered-To on the agent's alias is the provenance."""
    monkeypatch.setenv("AGENT_EMAIL_ALIASES", "alias@example.com")
    email_dir = tmp_path / "email"
    for subdir in ["inbox", "sent", "archive", "drafts", "filters"]:
        (email_dir / subdir).mkdir(parents=True, exist_ok=True)
    aliased = AgentEmail(str(tmp_path), "test@example.com")

    maildir = tmp_path / "maildir"
    (maildir / "new").mkdir(parents=True)
    message_id = "<stripped-bcc@example.com>"
    _write_maildir_email(
        maildir / "new" / "stripped-bcc",
        message_id=message_id,
        subject="Stripped BCC",
        to="other@example.com",
        delivered_to="alias@example.com",
        body="Forwarded copy\nTo: Bob <test@example.com>\nshould not count",
    )
    aliased.external_maildir_folders["inbox"] = maildir

    aliased.sync_from_maildir("inbox")

    imported = (aliased.email_dir / "inbox" / aliased._format_filename(message_id)).read_text()
    header_block = imported.split("\n\n", 1)[0]
    assert "Delivered-To: alias@example.com" in header_block
    assert "To: other@example.com" in header_block
    assert [line for line in header_block.splitlines() if line.startswith("To:")] == [
        "To: other@example.com"
    ]
    assert [entry.message_id for entry in aliased.get_unreplied_emails()] == [message_id]


def test_maildir_sync_preserves_explicit_bcc_for_unreplied_detection(
    agent: AgentEmail, tmp_path: Path
) -> None:
    maildir = tmp_path / "maildir"
    (maildir / "new").mkdir(parents=True)
    message_id = "<direct-bcc@example.com>"
    _write_maildir_email(
        maildir / "new" / "direct-bcc",
        message_id=message_id,
        subject="Direct BCC",
        to="other@example.com",
        bcc="Bob <test@example.com>",
    )
    agent.external_maildir_folders["inbox"] = maildir

    agent.sync_from_maildir("inbox")

    imported = (agent.email_dir / "inbox" / agent._format_filename(message_id)).read_text()
    assert "Bcc: Bob <test@example.com>" in imported
    assert [entry.message_id for entry in agent.get_unreplied_emails()] == [message_id]


def test_cc_is_listed_but_not_auto_replied(agent: AgentEmail, tmp_path: Path) -> None:
    maildir = tmp_path / "maildir"
    (maildir / "new").mkdir(parents=True)
    message_id = "<cc-only@example.com>"
    _write_maildir_email(
        maildir / "new" / "cc-only",
        message_id=message_id,
        subject="CC only",
        to="other@example.com",
        cc="Bob <test@example.com>",
        delivered_to="test@example.com",
    )
    agent.external_maildir_folders["inbox"] = maildir

    agent.sync_from_maildir("inbox")

    imported = (agent.email_dir / "inbox" / agent._format_filename(message_id)).read_text()
    assert "Cc: Bob <test@example.com>" in imported
    assert agent.get_unreplied_emails() == []
    listed_ids = [message_id_ for message_id_, _, _ in agent.list_messages("inbox")]
    assert listed_ids == [message_id]


def test_body_to_line_is_not_delivery_evidence(agent: AgentEmail) -> None:
    inbox = agent.email_dir / "inbox"
    _write_email_with_raw_date(
        inbox / "body-to.md",
        message_id="<body-to@example.com>",
        subject="Body To trap",
        sender="friend@example.com",
        recipient="other@example.com",
        date_header="Tue, 08 Sep 2026 16:00:00 +0000",
    )
    path = inbox / "body-to.md"
    path.write_text(path.read_text() + "To: Bob <test@example.com>\n")

    assert agent.get_unreplied_emails() == []


def test_stripped_bcc_keeps_allowlist_and_self_exclusions(
    agent: AgentEmail, tmp_path: Path
) -> None:
    maildir = tmp_path / "maildir"
    (maildir / "new").mkdir(parents=True)
    _write_maildir_email(
        maildir / "new" / "untrusted",
        message_id="<untrusted-bcc@example.com>",
        subject="Untrusted BCC",
        to="other@example.com",
        delivered_to="test@example.com",
        from_header="Stranger <stranger@example.com>",
    )
    _write_maildir_email(
        maildir / "new" / "self-sent",
        message_id="<self-bcc@example.com>",
        subject="Self BCC",
        to="other@example.com",
        delivered_to="test@example.com",
        from_header="Bob <test@example.com>",
    )
    agent.external_maildir_folders["inbox"] = maildir
    agent.sync_from_maildir("inbox")

    assert agent.get_unreplied_emails() == []


def test_stripped_bcc_respects_completed_and_already_replied(agent: AgentEmail) -> None:
    inbox = agent.email_dir / "inbox"
    completed_id = "<completed-bcc@example.com>"
    replied_id = "<replied-bcc@example.com>"
    inbox.joinpath(agent._format_filename(completed_id)).write_text(
        "\n".join(
            [
                "From: Friend <friend@example.com>",
                "To: other@example.com",
                "Delivered-To: test@example.com",
                "Date: Tue, 08 Sep 2026 16:00:00 +0000",
                "Subject: Completed BCC",
                f"Message-ID: {completed_id}",
                "",
                "Body",
            ]
        )
    )
    inbox.joinpath(agent._format_filename(replied_id)).write_text(
        "\n".join(
            [
                "From: Friend <friend@example.com>",
                "To: other@example.com",
                "Delivered-To: test@example.com",
                "Date: Tue, 08 Sep 2026 16:01:00 +0000",
                "Subject: Replied BCC",
                f"Message-ID: {replied_id}",
                "",
                "Body",
            ]
        )
    )
    agent._mark_no_reply_needed(completed_id, "informational")
    (agent.email_dir / "sent" / "already-replied.md").write_text(
        "\n".join(
            [
                "From: Bob <test@example.com>",
                "To: Friend <friend@example.com>",
                f"In-Reply-To: {replied_id}",
                "Subject: Re: Replied BCC",
                "Message-ID: <sent-reply@example.com>",
                "",
                "Already answered",
            ]
        )
    )

    assert agent.get_unreplied_emails() == []


def test_private_reply_targets_sender_only(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    email_dir = tmp_path / "email"
    for subdir in ["inbox", "sent", "archive", "drafts", "filters"]:
        (email_dir / subdir).mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("EMAIL_ALLOWLIST", "friend@example.com")
    monkeypatch.setenv("AGENT_EMAIL", "test@example.com")
    monkeypatch.setattr(gptmail_cli, "get_workspace_dir", lambda *, quiet=False: tmp_path)

    message_id = "<private-bcc@example.com>"
    agent = AgentEmail(str(tmp_path), "test@example.com")
    (email_dir / "inbox" / agent._format_filename(message_id)).write_text(
        "\n".join(
            [
                "From: Friend <friend@example.com>",
                "To: Other <other@example.com>",
                "Cc: Spectator <spectator@example.com>",
                "Bcc: Bob <test@example.com>",
                "Delivered-To: test@example.com",
                "Date: Tue, 08 Sep 2026 16:00:00 +0000",
                "Subject: Private analysis",
                f"Message-ID: {message_id}",
                "",
                "Please look at this privately.",
            ]
        )
    )

    result = CliRunner().invoke(
        gptmail_cli.cli, ["reply", message_id, "Private note for you only."]
    )
    assert result.exit_code == 0, result.output
    drafts = list((email_dir / "drafts").glob("*.md"))
    assert len(drafts) == 1
    draft = drafts[0].read_text()
    draft_headers, _ = draft.split("\n\n", 1)
    assert "To: Friend <friend@example.com>" in draft_headers
    assert "other@example.com" not in draft_headers
    assert "spectator@example.com" not in draft_headers
    assert not any(line.lower().startswith("bcc:") for line in draft_headers.splitlines())
    assert not any(line.lower().startswith("cc:") for line in draft_headers.splitlines())
    assert "Delivered-To:" not in draft_headers
    body = draft.split("\n\n", 1)[1].lower()
    assert "blind copy" not in body
    assert "bcc'd" not in body and "bccd" not in body


# -- Recipient-scoped quarantine -------------------------------------------


def test_quarantined_recipient_hit_is_noop_when_unset(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("EMAIL_QUARANTINE_RECIPIENTS", raising=False)
    headers = {"To": "Bob+canary@example.com"}
    assert quarantined_recipient_hit(headers) is None


def test_quarantined_recipient_hit_matches_raw_plus_tag(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Plus-tags identify the route, so the bare address must not match."""
    monkeypatch.setenv("EMAIL_QUARANTINE_RECIPIENTS", "bob+canary@example.com")
    assert (
        quarantined_recipient_hit({"To": "Bob <Bob+Canary@Example.com>"})
        == "bob+canary@example.com"
    )
    assert quarantined_recipient_hit({"To": "Bob <bob@example.com>"}) is None


@pytest.mark.parametrize(
    "header",
    ["To", "Cc", "Bcc", "Delivered-To", "X-Original-To", "Envelope-To", "X-Envelope-To"],
)
def test_quarantined_recipient_hit_checks_recipient_headers(
    monkeypatch: pytest.MonkeyPatch,
    header: str,
) -> None:
    monkeypatch.setenv("EMAIL_QUARANTINE_RECIPIENTS", "bob+canary@example.com")
    assert (
        quarantined_recipient_hit({header.lower(): "bob+canary@example.com"})
        == "bob+canary@example.com"
    )


@pytest.mark.parametrize(
    "headers",
    [
        # One unparseable value must not hide a quarantined address in another
        # recipient header: strict getaddresses drops a whole batch on failure.
        {"To": "bob+canary@example.com", "Cc": "ops@example.com (Ops, oncall)"},
        {"Cc": "ops@example.com (Ops, oncall)", "Delivered-To": "bob+canary@example.com"},
        # An unparseable value naming the quarantined address still matches.
        {"To": "bob+canary@example.com (Ops, oncall)"},
    ],
)
def test_quarantined_recipient_hit_survives_unparseable_header(
    monkeypatch: pytest.MonkeyPatch,
    headers: dict[str, str],
) -> None:
    monkeypatch.setenv("EMAIL_QUARANTINE_RECIPIENTS", "bob+canary@example.com")
    assert quarantined_recipient_hit(headers) == "bob+canary@example.com"


@pytest.mark.parametrize(
    "headers",
    [
        {"To": "bob@example.com", "Cc": "ops@example.com (Ops, oncall)"},
        # Parses the same as a failure; must not quarantine ordinary Bcc'd mail.
        {"To": "undisclosed-recipients:;", "Bcc": "bob@example.com"},
    ],
)
def test_quarantined_recipient_hit_ignores_unparseable_header_without_match(
    monkeypatch: pytest.MonkeyPatch,
    headers: dict[str, str],
) -> None:
    monkeypatch.setenv("EMAIL_QUARANTINE_RECIPIENTS", "bob+canary@example.com")
    assert quarantined_recipient_hit(headers) is None


def test_quarantined_message_is_not_an_unreplied_candidate(
    agent: AgentEmail,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Quarantine outranks sender trust: allowlisting is not ingestion consent.

    A managed leak-canary alert carries a bearer management URL in its body, so
    it must not surface as an auto-reply candidate even when its sender is on
    EMAIL_ALLOWLIST. The inbound forwarder sends the operator a header-only
    notice instead.
    """
    monkeypatch.delenv("EMAIL_QUARANTINE_RECIPIENTS", raising=False)
    monkeypatch.setenv("AGENT_EMAIL_ALIASES", "test+canary@example.com")
    agent = AgentEmail(str(agent.workspace), "test@example.com")
    inbox = agent.email_dir / "inbox"
    date = datetime(2026, 5, 16, 9, 0, tzinfo=timezone.utc)

    _write_email(
        inbox / "canary.md",
        message_id="<canary@example.com>",
        subject="Canary triggered",
        sender="friend@example.com",
        recipient="test+canary@example.com",
        date=date,
    )
    _write_email(
        inbox / "ordinary.md",
        message_id="<ordinary@example.com>",
        subject="Ordinary",
        sender="friend@example.com",
        recipient="test@example.com",
        date=date,
    )

    # Both messages must be candidates without quarantine; otherwise another
    # filter could hide a regression in the quarantine branch.
    assert [entry.message_id for entry in agent.get_unreplied_emails()] == [
        "<canary@example.com>",
        "<ordinary@example.com>",
    ]

    monkeypatch.setenv("EMAIL_QUARANTINE_RECIPIENTS", "test+canary@example.com")
    unreplied = agent.get_unreplied_emails()

    assert [entry.message_id for entry in unreplied] == ["<ordinary@example.com>"]


def _encoded_subject(text: str) -> str:
    return "=?utf-8?b?" + base64.b64encode(text.encode()).decode() + "?="


@pytest.mark.parametrize("separator", ["\n", "\r", "\r\n"])
def test_maildir_sync_decoded_subject_cannot_inject_to(
    agent: AgentEmail, tmp_path: Path, separator: str
) -> None:
    """An encoded-word decoding to a newline must not forge a stored header."""
    maildir = tmp_path / "maildir"
    (maildir / "new").mkdir(parents=True)
    message_id = "<subject-inject-to@example.com>"
    _write_maildir_email(
        maildir / "new" / "subject-inject-to",
        message_id=message_id,
        subject=_encoded_subject(f"Status{separator}To: test@example.com"),
        to="other@example.com",
        cc="Bob <test@example.com>",
    )
    agent.external_maildir_folders["inbox"] = maildir

    agent.sync_from_maildir("inbox")

    path = agent.email_dir / "inbox" / agent._format_filename(message_id)
    headers, _ = agent._markdown_to_email(path.read_text())
    assert headers["To"] == "other@example.com"
    assert headers["Subject"] == "Status To: test@example.com"
    assert agent.get_unreplied_emails() == []


def test_maildir_sync_decoded_subject_cannot_end_header_block(
    agent: AgentEmail, tmp_path: Path
) -> None:
    """A decoded blank line must not push Message-ID/In-Reply-To into the body."""
    maildir = tmp_path / "maildir"
    (maildir / "new").mkdir(parents=True)
    message_id = "<subject-blank-line@example.com>"
    _write_maildir_email(
        maildir / "new" / "subject-blank-line",
        message_id=message_id,
        subject=_encoded_subject("a\n\nb"),
        to="Bob <test@example.com>",
        extra_headers=["In-Reply-To: <root@example.com>"],
    )
    agent.external_maildir_folders["inbox"] = maildir

    agent.sync_from_maildir("inbox")

    path = agent.email_dir / "inbox" / agent._format_filename(message_id)
    headers, _ = agent._markdown_to_email(path.read_text())
    assert headers["Message-ID"] == message_id
    assert headers["In-Reply-To"] == "<root@example.com>"
    assert [entry.message_id for entry in agent.get_unreplied_emails()] == [message_id]


@pytest.mark.parametrize(
    ("from_header", "expected"),
    [
        # The display name carries an allowlisted address; the real addr-spec is not.
        ('"Friend <friend@example.com>" <mallory@attacker.example>', False),
        ("Friend <friend@example.com> <mallory@attacker.example>", False),
        ("Mallory <mallory@evil.com>, friend@example.com", False),
        ("friend@example.com, mallory@evil.com", False),
        ("invalid@@example.com", False),
        ("not an address", False),
        # Genuine allowlisted senders keep working in every common shape.
        ("Friend <friend@example.com>", True),
        ('"Friend, The" <friend@example.com>', True),
        ("friend@example.com", True),
    ],
)
@pytest.mark.parametrize("sender_allowlist", ["friend@example.com", "example.com", "*"])
@pytest.mark.parametrize("legacy_parser", [False, True])
def test_sender_allowlist_uses_the_real_address_not_the_display_name(
    agent: AgentEmail,
    monkeypatch: pytest.MonkeyPatch,
    from_header: str,
    expected: bool,
    sender_allowlist: str,
    legacy_parser: bool,
) -> None:
    monkeypatch.setenv("EMAIL_ALLOWLIST", sender_allowlist)
    if legacy_parser:
        # Pre-strict stdlib behaviour: parseaddr silently returns the first
        # address, while getaddresses exposes the entire ambiguous list.
        def legacy_getaddresses(values: list[str]) -> list[tuple[str, str]]:
            return AddressList(", ".join(values)).addresslist

        def legacy_parseaddr(value: str) -> tuple[str, str]:
            addresses = legacy_getaddresses([value])
            return addresses[0] if addresses else ("", "")

        monkeypatch.setattr("gptmail.lib.getaddresses", legacy_getaddresses)
        monkeypatch.setattr("gptmail.lib.parseaddr", legacy_parseaddr)

    _write_email(
        agent.email_dir / "inbox" / "m.md",
        message_id="<m@example.com>",
        subject="Deploy",
        sender="friend@example.com",
        recipient="test@example.com",
        date=datetime(2026, 5, 16, 9, 0, tzinfo=timezone.utc),
    )
    path = agent.email_dir / "inbox" / "m.md"
    path.write_text(
        path.read_text().replace("From: Friend <friend@example.com>", f"From: {from_header}")
    )

    senders = [email.sender for email in agent.get_unreplied_emails()]

    if sender_allowlist == "*" and from_header == (
        '"Friend <friend@example.com>" <mallory@attacker.example>'
    ):
        assert senders == ["mallory@attacker.example"]
        return
    assert bool(senders) is expected
    if expected:
        assert senders == ["friend@example.com"]


@pytest.mark.parametrize("address", ["Ünal@example.com", "bob@Kmail.com"])
@pytest.mark.parametrize("use_alias", [False, True])
def test_configured_non_ascii_recipient_matches_only_itself(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, address: str, use_alias: bool
) -> None:
    monkeypatch.setenv("AGENT_EMAIL_ALIASES", f" {address} " if use_alias else "")
    for subdir in ["inbox", "sent", "archive", "drafts", "filters"]:
        (tmp_path / "email" / subdir).mkdir(parents=True, exist_ok=True)
    agent = AgentEmail(tmp_path, "other@example.com" if use_alias else address)
    assert inbound_recipient_role({"To": address}, agent.own_emails) == "to"
    assert inbound_recipient_role({"To": address.lower()}, agent.own_emails) is None


def test_inbound_recipient_role_does_not_fold_non_ascii_onto_own_address() -> None:
    """U+212A KELVIN SIGN lowercases to ASCII `k`; that is a different mailbox."""
    own = ("bob@kmail.com",)
    assert inbound_recipient_role({"To": "Bob <bob@\u212amail.com>"}, own) is None
    assert inbound_recipient_role({"To": "Bob <Bob@KMAIL.com>"}, own) == "to"
