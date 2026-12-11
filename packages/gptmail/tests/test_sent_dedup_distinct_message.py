"""Sent dedup must keep a *different* sent message (gptme/gptme-contrib#3092).

The sent rules (Subject + To + Date, or In-Reply-To + Date + Subject) ignore the
body so Gmail's Sent copy of a locally-sent message still matches when Gmail
re-renders it. Applied to two copies that both came from the maildir, they
dropped a different message sent within two minutes, such as a correction.
"""

from pathlib import Path

import pytest
from gptmail.lib import AgentEmail


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    ws = tmp_path / "ws"
    for folder in ["inbox", "sent", "archive", "drafts", "filters"]:
        (ws / "email" / folder).mkdir(parents=True)
    maildir = tmp_path / "maildir" / "Sent"
    for sub in ("cur", "new", "tmp"):
        (maildir / sub).mkdir(parents=True)
    monkeypatch.setenv("MAILDIR_SENT", str(maildir))
    return ws, maildir


def _sent(mid: str, date: str, body: str, in_reply_to: str = "") -> str:
    headers = (
        "From: bob@example.com\nTo: alice@example.com\n"
        f"Date: {date}\nSubject: Weekly report\nMessage-ID: <{mid}@example.com>\n"
    )
    if in_reply_to:
        headers += f"In-Reply-To: {in_reply_to}\n"
    return headers + f"\n{body}\n"


def _sync(ws: Path, maildir: Path, name: str, raw: str) -> None:
    (maildir / "new" / name).write_text(raw)
    AgentEmail(str(ws), "bob@example.com").sync_from_maildir("sent")


def _stored(ws: Path, mid: str) -> bool:
    return (ws / "email" / "sent" / f"{mid}_at_example.com.md").exists()


@pytest.mark.parametrize("in_reply_to", ["", "<orig@example.com>"])
def test_different_sent_message_within_two_minutes_is_kept(
    env: tuple[Path, Path], in_reply_to: str
) -> None:
    ws, maildir = env
    _sync(
        ws,
        maildir,
        "1",
        _sent("w1", "Mon, 01 Jan 2024 10:00:00 +0000", "Report: all green.", in_reply_to),
    )
    _sync(
        ws,
        maildir,
        "2",
        _sent(
            "w2",
            "Mon, 01 Jan 2024 10:01:10 +0000",
            "CORRECTION: ignore the previous mail, production is DOWN.",
            in_reply_to,
        ),
    )
    assert _stored(ws, "w1")
    assert _stored(ws, "w2")


@pytest.mark.parametrize("in_reply_to", ["", "<orig@example.com>"])
def test_maildir_copy_with_same_body_is_still_dropped(
    env: tuple[Path, Path], in_reply_to: str
) -> None:
    ws, maildir = env
    body = "Report: all green."
    _sync(ws, maildir, "1", _sent("w1", "Mon, 01 Jan 2024 10:00:00 +0000", body, in_reply_to))
    # Same message re-delivered with a reassigned Message-ID.
    _sync(ws, maildir, "2", _sent("w1b", "Mon, 01 Jan 2024 10:00:30 +0000", body, in_reply_to))
    assert _stored(ws, "w1")
    assert not _stored(ws, "w1b")


@pytest.mark.parametrize("in_reply_to", ["", "<orig@example.com>"])
def test_gmail_copy_of_local_send_with_rerendered_body_is_dropped(
    env: tuple[Path, Path], in_reply_to: str
) -> None:
    """The case the body-blind rule exists for still deduplicates."""
    ws, maildir = env
    agent = AgentEmail(str(ws), "bob@example.com")
    local = ws / "email" / "sent" / "local_at_example.com.md"
    local.write_text(_sent("local", "Mon, 01 Jan 2024 10:00:00 +0000", "**Report**", in_reply_to))
    agent._record_local_send(local)

    gmail_copy = _sent(
        "gmail",
        "Mon, 01 Jan 2024 10:00:20 +0000",
        "<p><strong>Report</strong></p>",
        in_reply_to,
    )
    _sync(ws, maildir, "1", gmail_copy)
    assert not _stored(ws, "gmail")
