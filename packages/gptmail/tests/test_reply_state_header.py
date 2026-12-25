"""An inbox message counts as replied to only through a sent In-Reply-To header."""

from pathlib import Path

import pytest

from gptmail.communication_utils.state.tracking import MessageState
from gptmail.lib import AgentEmail

AGENT = "agent@example.org"
OPERATOR = "operator@example.com"
MESSAGE_ID = "<op-1@example.com>"


@pytest.fixture
def workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    for name in ("AGENT_EMAIL_ALIASES", "EMAIL_QUARANTINE_RECIPIENTS"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("AGENT_EMAIL", AGENT)
    monkeypatch.setenv("EMAIL_ALLOWLIST", OPERATOR)
    for folder in ("inbox", "sent", "archive", "drafts", "filters"):
        (tmp_path / "email" / folder).mkdir(parents=True)
    (tmp_path / "email" / "inbox" / "op-1.md").write_text(
        f"From: {OPERATOR}\nTo: {AGENT}\nDate: Thu, 10 Dec 2026 10:00:00 +0000\n"
        f"Subject: please summarize the report\nMessage-ID: {MESSAGE_ID}\n\nHi.\n"
    )
    return tmp_path


def _unreplied_after_sending(workspace: Path, sent: str) -> list[str]:
    (workspace / "email" / "sent" / "sent.md").write_text(sent)
    return [m.message_id for m in AgentEmail(str(workspace)).get_unreplied_emails()]


@pytest.mark.parametrize(
    "sent",
    [
        f"Subject: [UNTRUSTED FWD] In-Reply-To: {MESSAGE_ID}\n\nForwarded.\n",
        f"Subject: Fwd\n\n> In-Reply-To: {MESSAGE_ID}\n",
        f"Subject: Fwd\n X\n In-Reply-To: {MESSAGE_ID}\n\nFolded subject.\n",
        "Subject: Re: other\nIn-Reply-To: <op-10@example.com>\n\nOther reply.\n",
        "Subject: New mail\nIn-Reply-To:\n\nEmpty header.\n",
        f"Subject: Re\nIn-Reply-To: <other@example.com> (see (a) {MESSAGE_ID})\n\nComment.\n",
        f"Subject: Re\nIn-Reply-To: (a \\) {MESSAGE_ID}) <other@example.com>\n\nEscaped.\n",
    ],
)
def test_text_that_looks_like_the_header_is_not_a_reply(workspace: Path, sent: str) -> None:
    assert _unreplied_after_sending(workspace, sent) == [MESSAGE_ID]


@pytest.mark.parametrize(
    "header",
    [
        f"In-Reply-To: {MESSAGE_ID}",
        f"In-Reply-To:\n {MESSAGE_ID}",
        "In-Reply-To: op-1@example.com",
        f"In-Reply-To: <first@example.com> {MESSAGE_ID}",
        f"In-Reply-To: (your mail) {MESSAGE_ID}",
    ],
)
def test_a_reply_header_removes_the_message_from_the_queue(workspace: Path, header: str) -> None:
    assert _unreplied_after_sending(workspace, f"Subject: Re\n{header}\n\nDone.\n") == []


def test_a_comment_after_the_message_id_does_not_hide_the_reply(workspace: Path) -> None:
    received = workspace / "email" / "inbox" / "op-1.md"
    received.write_text(received.read_text().replace(MESSAGE_ID, f"{MESSAGE_ID} (operator)"))

    sent = f"Subject: Re\nIn-Reply-To: {MESSAGE_ID} (operator)\n\nDone.\n"
    assert _unreplied_after_sending(workspace, sent) == []


def test_the_recheck_before_processing_reads_the_header_too(workspace: Path) -> None:
    """`is_handled` runs under the lock; a forged Subject must not skip the mail there."""
    sent = workspace / "email" / "sent" / "sent.md"
    email = AgentEmail(str(workspace))

    sent.write_text(f"Subject: [UNTRUSTED FWD] In-Reply-To: {MESSAGE_ID}\n\nForwarded.\n")
    assert not email.is_handled(MESSAGE_ID)

    sent.write_text(f"Subject: Re\nIn-Reply-To: {MESSAGE_ID}\n\nDone.\n")
    assert email.is_handled(MESSAGE_ID)


@pytest.mark.parametrize(
    "own_id", [f"x {MESSAGE_ID}", f"<x@example.net> {MESSAGE_ID}", f"x> {MESSAGE_ID} <y"]
)
def test_a_reply_answers_one_message_whatever_its_id_says(workspace: Path, own_id: str) -> None:
    """The sender of a mail chooses its Message-ID and can put another ID in it."""
    email = AgentEmail(str(workspace))
    email.compose("someone@example.net", "Re: question", "Answer.", reply_to=own_id)
    (draft,) = (workspace / "email" / "drafts").glob("*.md")
    draft.rename(workspace / "email" / "sent" / draft.name)

    assert email.is_handled(own_id)
    assert not email.is_handled(MESSAGE_ID)
    assert [m.message_id for m in email.get_unreplied_emails()] == [MESSAGE_ID]


def test_a_state_recorded_under_the_old_key_still_counts(workspace: Path) -> None:
    own_id = f"{MESSAGE_ID} (operator)"
    email = AgentEmail(str(workspace))
    email.tracker.set_message_state(
        conversation_id="email",
        message_id=own_id.strip("<>"),
        state=MessageState.COMPLETED,
    )

    assert email.is_handled(own_id)
    assert not email.is_handled(MESSAGE_ID)


def test_a_sent_reply_counts_after_it_is_archived(workspace: Path) -> None:
    """Archiving empties sent/, so the recorded state must find the same message."""
    own_id = f"{MESSAGE_ID} (operator)"
    received = workspace / "email" / "inbox" / "op-1.md"
    received.write_text(received.read_text().replace(MESSAGE_ID, own_id))
    email = AgentEmail(str(workspace))
    email._mark_replied("op-1@example.com", "<reply@example.org>")

    assert email.get_unreplied_emails() == []
    assert email.is_handled(own_id)
