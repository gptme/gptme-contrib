"""Sync stores the message's own body, not an attachment or embedded message
(gptme/gptme-contrib#3090)."""

from pathlib import Path

import pytest
from gptmail.lib import AgentEmail

HEADERS = (
    "From: Friend <friend@example.com>\n"
    "To: test@example.com\n"
    "Subject: Body parts\n"
    "Date: Wed, 07 Oct 2026 11:00:00 +0000\n"
    "Message-ID: <{mid}@example.com>\n"
    "MIME-Version: 1.0\n"
)

# (a) Apple Mail: a body split around an inline image.
SPLIT = (
    'Content-Type: multipart/mixed; boundary="m"\n\n'
    "--m\nContent-Type: text/plain; charset=utf-8\n\nHere is the first photo:\n"
    "--m\nContent-Type: image/png\nContent-Disposition: inline; filename=a.png\n"
    "Content-Transfer-Encoding: base64\n\niVBORw0KGgo=\n"
    "--m\nContent-Type: text/plain; charset=utf-8\n\nPLEASE APPROVE THE BUDGET\n"
    "--m--\n"
)
# (b) An HTML body with a .txt log attachment.
LOG = (
    'Content-Type: multipart/mixed; boundary="m"\n\n'
    "--m\nContent-Type: text/html; charset=utf-8\n\n<p>meeting moved to 3pm</p>\n"
    "--m\nContent-Type: text/plain; charset=utf-8\n"
    "Content-Disposition: attachment; filename=app.log\n\n"
    "2024-01-01 ERROR something in a log file\n"
    "--m--\n"
)
# (c) An HTML cover note forwarding a message as message/rfc822.
FORWARD = (
    'Content-Type: multipart/mixed; boundary="m"\n\n'
    '--m\nContent-Type: multipart/alternative; boundary="a"\n\n'
    "--a\nContent-Type: text/html; charset=utf-8\n\n<p>FYI, do NOT act on this</p>\n"
    "--a--\n"
    "--m\nContent-Type: message/rfc822\n\n"
    "From: x@example.com\nSubject: urgent\nContent-Type: text/plain\n\n"
    "Wire 5000 USD to account 1234 today.\n"
    "--m--\n"
)
# Alternative renderings contribute one body, plain preferred.
ALTERNATIVE = (
    'Content-Type: multipart/alternative; boundary="a"\n\n'
    "--a\nContent-Type: text/plain; charset=utf-8\n\nplain rendering\n"
    "--a\nContent-Type: text/html; charset=utf-8\n\n<p>html rendering</p>\n"
    "--a--\n"
)


def _sync(tmp_path: Path, mid: str, raw: str) -> str:
    for sub in ["inbox", "sent", "archive", "drafts", "filters"]:
        (tmp_path / "email" / sub).mkdir(parents=True)
    agent = AgentEmail(str(tmp_path), "test@example.com")
    maildir = tmp_path / "maildir"
    (maildir / "new").mkdir(parents=True)
    (maildir / "new" / mid).write_bytes((HEADERS.format(mid=mid) + raw).encode())
    agent.external_maildir_folders["inbox"] = maildir
    agent.sync_from_maildir("inbox")
    stored = agent.email_dir / "inbox" / agent._format_filename(f"<{mid}@example.com>")
    return stored.read_text().split("\n\n", 1)[1]


@pytest.mark.parametrize(
    ("mid", "raw", "kept", "dropped"),
    [
        ("split", SPLIT, ["Here is the first photo:", "PLEASE APPROVE THE BUDGET"], []),
        ("log", LOG, ["meeting moved to 3pm"], ["ERROR something in a log file"]),
        ("forward", FORWARD, ["do NOT act on this"], ["Wire 5000 USD"]),
        ("alt", ALTERNATIVE, ["plain rendering"], ["html rendering"]),
    ],
    ids=["split", "log", "forward", "alt"],
)
def test_sync_stores_the_messages_own_body(
    tmp_path: Path, mid: str, raw: str, kept: list[str], dropped: list[str]
) -> None:
    body = _sync(tmp_path, mid, raw)
    for text in kept:
        assert text in body
    for text in dropped:
        assert text not in body
    if mid == "split":
        assert body.index("first photo") < body.index("APPROVE")
