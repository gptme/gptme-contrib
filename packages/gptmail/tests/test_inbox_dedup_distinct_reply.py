"""Inbox dedup must keep a *different* same-sender reply (gptme/gptme-contrib#3092).

The same-thread rule (In-Reply-To + From + body) used to compare only the first
200 non-whitespace body characters and had no date bound, so a later reply that
shared a long prefix (HTML boilerplate, a confidentiality notice) was dropped.
"""

from pathlib import Path

import pytest
from gptmail.lib import AgentEmail

HTML_PRE = (
    '<!DOCTYPE html PUBLIC "-//W3C//DTD XHTML 1.0 Transitional//EN" '
    '"http://www.w3.org/TR/xhtml1/DTD/xhtml1-transitional.dtd">'
    '<html xmlns="http://www.w3.org/1999/xhtml">'
    '<head><meta http-equiv="Content-Type" content="text/html; charset=utf-8"></head><body>'
)
NOTICE = (
    "CONFIDENTIALITY NOTICE: This e-mail and any attachments are confidential and "
    "intended solely for the addressee. If you received it in error please notify "
    "the sender immediately and permanently delete it and all copies from your "
    "system. Thank you.\n\n"
)


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    ws = tmp_path / "ws"
    for folder in ["inbox", "sent", "archive", "drafts", "filters"]:
        (ws / "email" / folder).mkdir(parents=True)
    maildir = tmp_path / "maildir" / "INBOX"
    for sub in ("cur", "new", "tmp"):
        (maildir / sub).mkdir(parents=True)
    monkeypatch.setenv("MAILDIR_INBOX", str(maildir))
    return ws, maildir


def _html(mid: str, date: str, text: str) -> str:
    return (
        "From: Alice <alice@example.com>\nTo: bob@example.com\n"
        f"Date: {date}\nSubject: Re: Contract\nMessage-ID: <{mid}@example.com>\n"
        "In-Reply-To: <orig@example.com>\nMIME-Version: 1.0\n"
        "Content-Type: text/html; charset=utf-8\n\n"
        f"{HTML_PRE}<p>{text}</p></body></html>\n"
    )


def _plain(mid: str, date: str, text: str) -> str:
    return (
        "From: Alice <alice@example.com>\nTo: bob@example.com\n"
        f"Date: {date}\nSubject: Re: Contract\nMessage-ID: <{mid}@example.com>\n"
        f"In-Reply-To: <orig@example.com>\n\n{NOTICE}{text}\n"
    )


def _sync(ws: Path, maildir: Path, name: str, raw: str) -> None:
    (maildir / "new" / name).write_text(raw)
    AgentEmail(str(ws), "bob@example.com").sync_from_maildir("inbox")


def _stored(ws: Path, mid: str) -> bool:
    return (ws / "email" / "inbox" / f"{mid}_at_example.com.md").exists()


def test_html_reply_sharing_boilerplate_prefix_is_kept(env: tuple[Path, Path]) -> None:
    ws, maildir = env
    _sync(
        ws, maildir, "1", _html("r1", "Mon, 01 Jan 2024 10:00:00 +0000", "Looks good, I approve.")
    )
    _sync(
        ws,
        maildir,
        "2",
        _html(
            "r2", "Mon, 08 Jan 2024 09:00:00 +0000", "WAIT - I retract my approval, do not sign."
        ),
    )
    assert _stored(ws, "r1")
    assert _stored(ws, "r2")


def test_plain_reply_sharing_long_notice_prefix_is_kept(env: tuple[Path, Path]) -> None:
    ws, maildir = env
    _sync(ws, maildir, "1", _plain("p1", "Tue, 02 Jan 2024 10:00:00 +0000", "Yes."))
    _sync(ws, maildir, "2", _plain("p2", "Fri, 05 Jan 2024 10:00:00 +0000", "Changed my mind: no."))
    assert _stored(ws, "p1")
    assert _stored(ws, "p2")


def test_identical_reply_resent_days_later_is_kept(env: tuple[Path, Path]) -> None:
    """Same sender, same thread, same text — but days apart is a new message."""
    ws, maildir = env
    _sync(ws, maildir, "1", _plain("d1", "Mon, 01 Jan 2024 10:00:00 +0000", "Ping?"))
    _sync(ws, maildir, "2", _plain("d2", "Thu, 04 Jan 2024 10:00:00 +0000", "Ping?"))
    assert _stored(ws, "d1")
    assert _stored(ws, "d2")


@pytest.mark.parametrize("make", [_html, _plain])
def test_resynced_copy_with_new_message_id_is_still_a_duplicate(
    env: tuple[Path, Path], make
) -> None:
    """A copy re-delivered with a new Message-ID (same date and body) is still dropped."""
    ws, maildir = env
    _sync(ws, maildir, "1", make("c1", "Mon, 01 Jan 2024 10:00:00 +0000", "Looks good."))
    _sync(ws, maildir, "2", make("c2", "Mon, 01 Jan 2024 10:00:00 +0000", "Looks good."))
    assert _stored(ws, "c1")
    assert not _stored(ws, "c2")


@pytest.mark.parametrize("unknown_date", ["", "not a date"])
@pytest.mark.parametrize("unknown_first", [True, False])
def test_resynced_copy_with_unknown_date_is_still_a_duplicate(
    env: tuple[Path, Path], unknown_date: str, unknown_first: bool
) -> None:
    """An absent or malformed date cannot establish that a copy arrived later."""
    ws, maildir = env
    dates = [unknown_date, "Mon, 01 Jan 2024 10:00:00 +0000"]
    if not unknown_first:
        dates.reverse()
    _sync(ws, maildir, "1", _plain("u1", dates[0], "Looks good."))
    _sync(ws, maildir, "2", _plain("u2", dates[1], "Looks good."))
    assert _stored(ws, "u1")
    assert not _stored(ws, "u2")


@pytest.mark.parametrize("date", ["Mon, 01 Jan 2024 10:00:00", "Mon, 01 Jan 2024 10:00:00 -0000"])
def test_resynced_copy_with_zone_less_date_is_still_a_duplicate(
    env: tuple[Path, Path], date: str
) -> None:
    ws, maildir = env
    _sync(ws, maildir, "1", _plain("z1", date, "Looks good."))
    _sync(ws, maildir, "2", _plain("z2", "Mon, 01 Jan 2024 10:00:00 +0000", "Looks good."))
    assert _stored(ws, "z1")
    assert not _stored(ws, "z2")


def test_resynced_copy_with_nul_in_body_is_still_a_duplicate(env: tuple[Path, Path]) -> None:
    """Fingerprint normalization must match the body written by sync."""
    ws, maildir = env
    body = "a" * 201 + "\0tail"
    _sync(ws, maildir, "1", _plain("n1", "Mon, 01 Jan 2024 10:00:00 +0000", body))
    _sync(ws, maildir, "2", _plain("n2", "Mon, 01 Jan 2024 10:00:00 +0000", body))
    assert _stored(ws, "n1")
    assert not _stored(ws, "n2")


@pytest.mark.parametrize(
    "date",
    [
        "Mon, 01 Jan 99999999999999999999 10:00:00 +0000",
        "Mon, 01 Jan 2024 10:00:00 +99999999999999999999",
    ],
)
def test_overflowing_stored_date_does_not_remove_message_from_index(
    env: tuple[Path, Path], date: str
) -> None:
    """Stored markdown dates bypass the email policy's header parser."""
    from gptmail.lib import _dedup_date

    assert _dedup_date(date) is None
    ws, _ = env
    (ws / "email" / "inbox" / "stored.md").write_text(_plain("stored", date, "Looks good."))
    index = AgentEmail(str(ws), "bob@example.com")._build_message_index("inbox")
    entries = [entry for bucket in index.values() for entry in bucket]
    assert entries
    assert all(entry["date"] is None for entry in entries)
