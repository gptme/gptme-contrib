"""Every value of a repeated recipient header survives sync, parsing and dedup."""

from email._parseaddr import AddressList
from pathlib import Path

import pytest

from gptmail.lib import (
    AgentEmail,
    _same_stored_message,
    inbound_recipient_role,
    quarantined_recipient_hit,
)

OWN = "test@example.com"
TAGGED = "test+canary@example.com"
RECIPIENT_HEADERS = [
    "To",
    "Cc",
    "Bcc",
    "Delivered-To",
    "X-Original-To",
    "Envelope-To",
    "X-Envelope-To",
]


@pytest.fixture
def agent(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AgentEmail:
    monkeypatch.setenv("EMAIL_ALLOWLIST", "friend@example.com")
    monkeypatch.delenv("EMAIL_QUARANTINE_RECIPIENTS", raising=False)
    monkeypatch.delenv("AGENT_EMAIL_ALIASES", raising=False)
    for subdir in ["inbox", "sent", "archive", "drafts", "filters"]:
        (tmp_path / "email" / subdir).mkdir(parents=True)
    return AgentEmail(str(tmp_path), OWN)


def _maildir_message(
    maildir: Path, recipients: list[str], message_id: str = "<repeated@example.com>"
) -> None:
    (maildir / "new").mkdir(parents=True, exist_ok=True)
    lines = [
        *recipients,
        "From: Friend <friend@example.com>",
        "Date: Tue, 08 Sep 2026 16:00:00 +0000",
        "Subject: Repeated",
        f"Message-ID: {message_id}",
        "Content-Type: text/plain; charset=utf-8",
        "",
        "Body",
    ]
    (maildir / "new" / message_id.strip("<>")).write_text("\n".join(lines), encoding="utf-8")


@pytest.mark.parametrize("header", RECIPIENT_HEADERS)
@pytest.mark.parametrize("values", [(OWN, TAGGED), (TAGGED, OWN)])
def test_parse_keeps_every_recipient_value(
    agent: AgentEmail, monkeypatch: pytest.MonkeyPatch, header: str, values: tuple[str, str]
) -> None:
    monkeypatch.setenv("EMAIL_QUARANTINE_RECIPIENTS", TAGGED)
    headers = agent._parse_headers("\n".join(f"{header}: {value}" for value in values))
    assert headers == {header: ", ".join(values)}
    assert quarantined_recipient_hit(headers) == TAGGED


@pytest.mark.parametrize("names", [("Delivered-To", "delivered-to"), ("to", "To"), ("CC", "cc")])
def test_parse_joins_recipient_names_case_insensitively(
    agent: AgentEmail, monkeypatch: pytest.MonkeyPatch, names: tuple[str, str]
) -> None:
    monkeypatch.setenv("EMAIL_QUARANTINE_RECIPIENTS", TAGGED)
    headers = agent._parse_headers(f"{names[0]}: {TAGGED}\n{names[1]}: {OWN}")
    canonical = {name.lower(): name for name in RECIPIENT_HEADERS}[names[0].lower()]
    assert headers == {canonical: f"{TAGGED}, {OWN}"}
    assert quarantined_recipient_hit(headers) == TAGGED


@pytest.mark.parametrize(
    "other", ['"open <a@example.com>', "a@example.com (open", "", "a@x.com, ["]
)
def test_malformed_value_does_not_hide_a_repeated_one(
    agent: AgentEmail, monkeypatch: pytest.MonkeyPatch, other: str
) -> None:
    monkeypatch.setenv("EMAIL_QUARANTINE_RECIPIENTS", TAGGED)
    for values in ((other, TAGGED), (TAGGED, other)):
        headers = agent._parse_headers("\n".join(f"Delivered-To: {v}" for v in values))
        assert quarantined_recipient_hit(headers) == TAGGED


def test_parse_keeps_last_value_of_other_headers(agent: AgentEmail) -> None:
    assert agent._parse_headers("Subject: a\nSubject: b") == {"Subject": "b"}


@pytest.mark.parametrize("header", RECIPIENT_HEADERS)
@pytest.mark.parametrize("values", [(OWN, TAGGED), (TAGGED, OWN)])
def test_sync_keeps_every_recipient_value(
    agent: AgentEmail,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    header: str,
    values: tuple[str, str],
) -> None:
    recipients = [f"{header}: {value}" for value in values]
    if header == "Cc":  # Cc alone is never a reply candidate
        recipients.append(f"To: {OWN}")
    _maildir_message(tmp_path / "maildir", recipients)
    agent.external_maildir_folders["inbox"] = tmp_path / "maildir"
    agent.sync_from_maildir("inbox")

    [stored] = (agent.email_dir / "inbox").glob("*.md")
    head = stored.read_text(encoding="utf-8").split("\n\n", 1)[0].splitlines()
    assert [line for line in head if line.startswith(f"{header}:")] == recipients[:2]

    # A candidate without quarantine, so the empty result below is quarantine's.
    assert len(agent.get_unreplied_emails()) == 1
    monkeypatch.setenv("EMAIL_QUARANTINE_RECIPIENTS", TAGGED)
    assert agent.get_unreplied_emails() == []


def test_sent_copy_with_repeated_to_is_still_a_duplicate(agent: AgentEmail, tmp_path: Path) -> None:
    """Gmail may give the Sent copy a new Message-ID; dedup compares To."""
    maildir = tmp_path / "maildir"
    agent.external_maildir_folders["sent"] = maildir
    recipients = ["To: a@example.com", "To: b@example.com"]
    _maildir_message(maildir, recipients, "<one@example.com>")
    agent.sync_from_maildir("sent")
    _maildir_message(maildir, recipients, "<two@example.com>")
    agent.__dict__.pop("_message_index_cache", None)
    agent.sync_from_maildir("sent")
    assert len(list((agent.email_dir / "sent").glob("*.md"))) == 1


def test_copy_stored_with_only_the_first_value_is_the_same_message() -> None:
    new = "From: a@example.com\nTo: a@x.com\nTo: b@x.com\nDelivered-To: c@x.com\nDelivered-To: d@x.com\n\nBody"
    old = "From: a@example.com\nTo: a@x.com\nDelivered-To: c@x.com\n\nBody"
    assert _same_stored_message(old, new)
    assert not _same_stored_message(old.replace("To: a@x.com", "To: z@x.com"), new)
    assert not _same_stored_message(old, new.replace("Body", "Other"))


@pytest.mark.parametrize("full_copy_in", ["inbox", "archive"])
def test_archive_keeps_the_copy_with_every_recipient(agent: AgentEmail, full_copy_in: str) -> None:
    message_id = "<archived@example.com>"
    old = f"Message-ID: {message_id}\nFrom: a@example.com\nTo: a@x.com\n\nBody"
    full = old.replace("To: a@x.com", "To: a@x.com\nTo: b@x.com")
    name = agent._format_filename(message_id)
    for folder in ("inbox", "archive"):
        text = full if folder == full_copy_in else old
        (agent.email_dir / folder / name).write_text(text, encoding="utf-8")
    agent.archive(message_id)
    assert not (agent.email_dir / "inbox" / name).exists()
    assert (agent.email_dir / "archive" / name).read_text(encoding="utf-8") == full


@pytest.mark.parametrize("other", ['"open', 'a@x.com, "open', "a@x.com (open", "a@x.com, <b@x.com"])
def test_lenient_address_parser_does_not_hide_a_repeated_value(
    monkeypatch: pytest.MonkeyPatch, other: str
) -> None:
    """Python builds without strict ``getaddresses`` let an open quote swallow what follows."""
    monkeypatch.setenv("EMAIL_QUARANTINE_RECIPIENTS", TAGGED)
    monkeypatch.setattr(
        "gptmail.recipient_match.getaddresses",
        lambda values: list(AddressList(", ".join(values)).addresslist),
    )
    assert quarantined_recipient_hit({"To": f"{other}, {TAGGED}"}) == TAGGED
    assert quarantined_recipient_hit({"To": f"{other}, {OWN}"}) is None


@pytest.mark.parametrize("other", ['a@x.com:>"', '"n" <c@x.com>@(', 'a@x.com"x'])
@pytest.mark.parametrize("tagged", [f"Bob <{TAGGED}>", f'"Bob" <{TAGGED}>', f'"B, ob" <{TAGGED}>'])
def test_open_quote_does_not_swallow_the_next_named_address(
    monkeypatch: pytest.MonkeyPatch, other: str, tagged: str
) -> None:
    monkeypatch.setenv("EMAIL_QUARANTINE_RECIPIENTS", TAGGED)
    assert quarantined_recipient_hit({"To": f"{other}, {tagged}"}) == TAGGED
    assert quarantined_recipient_hit({"To": f"{other}, Bob <{OWN}>"}) is None


@pytest.mark.parametrize(
    "value",
    [
        f'"Doe, John" <not{TAGGED}>',
        f'"Doe, not{TAGGED}" <a@example.com>',
        f'"Doe, x.{TAGGED}" <a@example.com>',
        f'"Doe, {TAGGED}.org" <a@example.com>',
    ],
)
def test_longer_address_is_not_quarantined(monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    monkeypatch.setenv("EMAIL_QUARANTINE_RECIPIENTS", TAGGED)
    assert quarantined_recipient_hit({"To": value}) is None


@pytest.mark.parametrize("value", [f"(Ops ,={TAGGED}", f"[.{TAGGED}!", f'"open, not{TAGGED}'])
def test_quarantine_sees_every_unparseable_value_that_counts_as_ours(
    monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    monkeypatch.setenv("EMAIL_QUARANTINE_RECIPIENTS", TAGGED)
    assert inbound_recipient_role({"To": value}, (TAGGED,)) == "to"
    assert quarantined_recipient_hit({"To": value}) == TAGGED
