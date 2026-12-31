"""Sync stores the message's own body, not an attachment or embedded message
(gptme/gptme-contrib#3090)."""

from email import message_from_string
from pathlib import Path

import pytest
from gptmail.body_parts import body_parts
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
# A mailing-list footer is additive, not an alternative to the HTML body.
MIXED = (
    'Content-Type: multipart/mixed; boundary="m"\n\n'
    "--m\nContent-Type: text/html; charset=utf-8\n\n<p>meeting moved to 3pm</p>\n"
    "--m\nContent-Type: text/plain; charset=utf-8\n\nlist footer\n"
    "--m--\n"
)
# An attached multipart subtree must not contribute text either.
ATTACHED_CONTAINER = (
    'Content-Type: multipart/mixed; boundary="m"\n\n'
    "--m\nContent-Type: text/plain; charset=utf-8\n\ncover note\n"
    '--m\nContent-Type: multipart/mixed; boundary="f"\n'
    "Content-Disposition: attachment\n\n"
    "--f\nContent-Type: text/plain; charset=utf-8\n\nattached text\n--f--\n"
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
        ("mixed", MIXED, ["meeting moved to 3pm", "list footer"], []),
        ("attached", ATTACHED_CONTAINER, ["cover note"], ["attached text"]),
    ],
    ids=["split", "log", "forward", "alt", "mixed", "attached"],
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
    if mid == "mixed":
        assert body.index("meeting moved") < body.index("list footer")


@pytest.mark.parametrize("start", [None, "<body>"])
def test_related_uses_only_the_root_body(tmp_path: Path, start: str | None) -> None:
    root = (
        "--r\nContent-Type: text/html; charset=utf-8\nContent-ID: <body>\n\n"
        "<p>actual message</p>\n"
    )
    resource = (
        "--r\nContent-Type: text/plain; charset=utf-8\nContent-ID: <resource>\n\n" "resource data\n"
    )
    params = f'; start="{start}"' if start else ""
    raw = (
        f'Content-Type: multipart/related; boundary="r"{params}\n\n'
        + (resource + root if start else root + resource)
        + "--r--\n"
    )
    body = _sync(tmp_path, "related", raw)
    assert "actual message" in body
    assert "resource data" not in body


@pytest.mark.parametrize("raw", [LOG, FORWARD, MIXED], ids=["log", "forward", "mixed"])
def test_sync_deduplicates_body_with_a_new_message_id(tmp_path: Path, raw: str) -> None:
    _sync(tmp_path, "original", raw)
    agent = AgentEmail(str(tmp_path), "test@example.com")
    maildir = tmp_path / "maildir"
    (maildir / "new" / "redelivered").write_bytes(
        (HEADERS.format(mid="redelivered") + raw).encode()
    )
    agent.external_maildir_folders["inbox"] = maildir
    agent.sync_from_maildir("inbox")
    stored = list((agent.email_dir / "inbox").glob("*.md"))
    assert len(stored) == 1
    assert stored[0].name == agent._format_filename("<original@example.com>")


def test_sync_keeps_distinct_attachments_with_identical_cover_text(tmp_path: Path) -> None:
    _sync(tmp_path, "original", LOG)
    agent = AgentEmail(str(tmp_path), "test@example.com")
    maildir = tmp_path / "maildir"
    changed = LOG.replace("ERROR something in a log file", "ERROR different log contents")
    (maildir / "new" / "changed").write_bytes((HEADERS.format(mid="changed") + changed).encode())
    agent.external_maildir_folders["inbox"] = maildir
    agent.sync_from_maildir("inbox")
    assert len(list((agent.email_dir / "inbox").glob("*.md"))) == 2


def test_sent_multipart_echo_matches_existing_local_markdown(tmp_path: Path) -> None:
    from email import policy
    from email.parser import Parser

    _sync(tmp_path, "original", ALTERNATIVE)
    agent = AgentEmail(str(tmp_path), "test@example.com")
    stored = agent.email_dir / "inbox" / agent._format_filename("<original@example.com>")
    local = "\n".join(
        line
        for line in stored.read_text().splitlines()
        if not line.startswith("X-Gptmail-Mime-Digest:")
    )
    (agent.email_dir / "sent" / stored.name).write_text(local)
    incoming = Parser(policy=policy.default).parsestr(HEADERS.format(mid="echo") + ALTERNATIVE)
    assert agent._is_duplicate_message(incoming, "sent")


def test_forwarded_headers_are_part_of_the_digest() -> None:
    from email import policy
    from email.parser import Parser

    from gptmail.body_parts import mime_digest

    parser = Parser(policy=policy.default)
    original = parser.parsestr(HEADERS.format(mid="original") + FORWARD)
    changed = parser.parsestr(
        HEADERS.format(mid="changed") + FORWARD.replace("Subject: urgent", "Subject: cancelled")
    )
    assert mime_digest(original) != mime_digest(changed)


def test_digest_is_a_late_sync_header() -> None:
    from gptmail.lib import _same_stored_message

    old = "Subject: body\n\nplain rendering"
    new = "Subject: body\nX-Gptmail-Mime-Digest: abc\n\nplain rendering"
    assert _same_stored_message(old, new)
    assert not _same_stored_message(new, new.replace("abc", "def"))


def test_global_forward_is_not_the_outer_body(tmp_path: Path) -> None:
    body = _sync(tmp_path, "global", FORWARD.replace("message/rfc822", "message/global"))
    assert "do NOT act on this" in body
    assert "Wire 5000" not in body


def test_text_newlines_do_not_change_mime_digest() -> None:
    from email import policy
    from email.parser import Parser

    from gptmail.body_parts import mime_digest

    raw = HEADERS.format(mid="newlines") + SPLIT
    parser = Parser(policy=policy.default)
    assert mime_digest(parser.parsestr(raw)) == mime_digest(
        parser.parsestr(raw.replace("\n", "\r\n"))
    )


@pytest.mark.parametrize(
    ("blank", "charset"),
    [
        ("", "utf-8"),
        ("\n", "utf-8"),
        (" \n\n", "utf-8"),
        ("=C2=A0\n", "utf-8"),
        ("=A0\n", "iso-8859-1"),
        ("\n", "x-unknown"),
    ],
)
def test_blank_plain_alternative_falls_back_to_html(blank: str, charset: str):
    message = message_from_string(
        'Content-Type: multipart/alternative; boundary="a"\n\n'
        f"--a\nContent-Type: text/plain; charset={charset}\n"
        f"Content-Transfer-Encoding: quoted-printable\n\n{blank}\n"
        "--a\nContent-Type: text/html; charset=utf-8\n\n<p>moved to Friday</p>\n--a--\n"
    )
    assert ["moved to Friday" in part.get_payload() for part in body_parts(message)] == [True]
