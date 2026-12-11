"""Sent dedup must keep a *different* sent message (gptme/gptme-contrib#3092).

The sent rules (Subject + To + Date, or In-Reply-To + Date + Subject) ignored the
body, so a different message sent within two minutes, such as a correction, was
dropped as a copy. Gmail's Sent copy of a message sent with send() must still
match the stored local copy.
"""

import re
import subprocess
from pathlib import Path
from typing import Any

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


def _send_and_capture(ws: Path, body: str, in_reply_to: str) -> bytes:
    """Send a draft through the real send() path and return the delivered MIME."""
    delivered: list[bytes] = []

    def fake_run(cmd: Any, input: bytes = b"", **kwargs: Any) -> Any:
        delivered.append(input)
        return subprocess.CompletedProcess(cmd, 0, b"", b"")

    headers = (
        "To: alice@example.com\nSubject: Weekly report\n" "Date: Mon, 01 Jan 2024 10:00:00 +0000\n"
    )
    if in_reply_to:
        headers += f"In-Reply-To: {in_reply_to}\n"
    (ws / "email" / "drafts" / "d1.md").write_text(headers + "\n" + body + "\n")
    with pytest.MonkeyPatch.context() as mp:
        mp.setenv("EMAIL_SEND_ALLOWLIST", "alice@example.com")
        mp.setattr(subprocess, "run", fake_run)
        agent = AgentEmail(str(ws), "bob@example.com")
        mp.setattr(agent, "_validate_msmtp_config", lambda: True)
        agent.send("d1")
    assert len(delivered) == 1
    return delivered[0]


def _as_gmail_copy(mime: bytes, mid: str, date: str) -> bytes:
    """Gmail's Sent copy: same content, reassigned Message-ID, its own Date."""
    mime = re.sub(rb"(?mi)^Message-ID:.*$", f"Message-ID: <{mid}@example.com>".encode(), mime)
    return re.sub(rb"(?mi)^Date:.*$", f"Date: {date}".encode(), mime)


BODIES = [
    "**Report**: all green.\n\n- one\n- two",
    "<html><body><p>Report: <b>all green</b>.</p></body></html>",
    "Rapport: allt grönt. Ünïcödé ✓ " + "long line " * 40,
]


@pytest.mark.parametrize("in_reply_to", ["", "<orig@example.com>"])
@pytest.mark.parametrize("body", BODIES)
def test_gmail_copy_of_local_send_is_dropped(
    env: tuple[Path, Path], capsys: pytest.CaptureFixture[str], body: str, in_reply_to: str
) -> None:
    """The case the old body-blind rule existed for still deduplicates."""
    ws, maildir = env
    mime = _send_and_capture(ws, body, in_reply_to)
    (maildir / "new" / "1").write_bytes(
        _as_gmail_copy(mime, "gmail", "Mon, 01 Jan 2024 10:00:20 +0000")
    )
    capsys.readouterr()
    AgentEmail(str(ws), "bob@example.com").sync_from_maildir("sent")
    assert "Skipping duplicate message" in capsys.readouterr().out
    assert not _stored(ws, "gmail")


@pytest.mark.parametrize("in_reply_to", ["", "<orig@example.com>"])
def test_different_message_after_local_send_is_kept(
    env: tuple[Path, Path], in_reply_to: str
) -> None:
    """A correction sent from another client a minute after a local send is new."""
    ws, maildir = env
    _send_and_capture(ws, "Report: all green.", in_reply_to)
    _sync(
        ws,
        maildir,
        "1",
        _sent(
            "web",
            "Mon, 01 Jan 2024 10:01:00 +0000",
            "CORRECTION: ignore the previous mail, production is DOWN.",
            in_reply_to,
        ),
    )
    assert _stored(ws, "web")
