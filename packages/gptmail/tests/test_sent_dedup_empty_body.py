"""Sent-mail dedup semantics for empty bodies and attachment-only messages.

Follow-up to gptme/gptme-contrib#4373 (issue #4401). Callers: only
``sync_from_maildir`` reaches ``_is_duplicate_message``. For the ``sent``
folder a candidate must share In-Reply-To, Subject and To (the index key) and
a Date within two minutes; the whole-body fingerprint of two empty bodies is
equal (``""``), so on an empty body the envelope alone decides:

* same envelope, within two minutes: a re-delivered copy (nothing else
  distinguishes two empty plain mails);
* any envelope field differing, or the second mail more than two minutes
  later: distinct messages;
* attachment-only mails are told apart by their MIME digest. A plain stored
  mail has no digest, but must not swallow a later mail that carries one
  (this used to drop attachment-only mail, for empty and non-empty bodies).
"""

from email.message import EmailMessage
from pathlib import Path

import pytest
from gptmail.lib import AgentEmail

D0 = "Mon, 01 Jan 2024 10:00:00 +0000"
D_NEAR = "Mon, 01 Jan 2024 10:01:00 +0000"
D_FAR = "Mon, 01 Jan 2024 10:05:00 +0000"


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    ws = tmp_path / "ws"
    for folder in ["inbox", "sent", "archive", "drafts", "filters"]:
        (ws / "email" / folder).mkdir(parents=True)
    maildir = tmp_path / "maildir" / "Sent"
    for sub in ("cur", "new", "tmp"):
        (maildir / sub).mkdir(parents=True)
    monkeypatch.setenv("MAILDIR_SENT", str(maildir))
    monkeypatch.setenv("MAILDIR_INBOX", str(maildir))
    return ws, maildir


def _mail(
    mid: str,
    date: str = D0,
    *,
    subject: str = "Report",
    to: str = "alice@example.com",
    in_reply_to: str = "",
    body: str = "",
    attachment: bytes | None = None,
) -> bytes:
    msg = EmailMessage()
    msg["From"] = "bob@example.com"
    msg["To"] = to
    msg["Date"] = date
    msg["Subject"] = subject
    msg["Message-ID"] = f"<{mid}@example.com>"
    if in_reply_to:
        msg["In-Reply-To"] = in_reply_to
    msg.set_content(body)
    if attachment is not None:
        msg.add_attachment(
            attachment, maintype="application", subtype="octet-stream", filename="a.bin"
        )
    return msg.as_bytes()


def _import(ws: Path, maildir: Path, folder: str, *raws: bytes) -> list[str]:
    """Sync each raw message in its own run; return the stored Message-ID stems."""
    for i, raw in enumerate(raws):
        (maildir / "new" / f"m{i}").write_bytes(raw)
        AgentEmail(str(ws), "bob@example.com").sync_from_maildir(folder)
    return sorted(
        p.name.removesuffix("_at_example.com.md") for p in (ws / "email" / folder).glob("*.md")
    )


@pytest.mark.parametrize("in_reply_to", ["", "<orig@example.com>"])
def test_empty_plain_same_envelope_within_window_is_one_message(
    env: tuple[Path, Path], in_reply_to: str
) -> None:
    ws, maildir = env
    kept = _import(
        ws,
        maildir,
        "sent",
        _mail("a", in_reply_to=in_reply_to),
        _mail("b", D_NEAR, in_reply_to=in_reply_to),
    )
    assert kept == ["a"]


@pytest.mark.parametrize(
    "second",
    [
        pytest.param({"date": D_FAR}, id="later-than-two-minutes"),
        pytest.param({"subject": "Other"}, id="different-subject"),
        pytest.param({"to": "carol@example.com"}, id="different-recipient"),
        pytest.param({"in_reply_to": "<p@example.com>"}, id="different-in-reply-to"),
    ],
)
def test_empty_plain_with_other_envelope_is_kept(
    env: tuple[Path, Path], second: dict[str, str]
) -> None:
    ws, maildir = env
    fields = {"date": D_NEAR, "in_reply_to": "<o@example.com>", **second}
    kept = _import(
        ws,
        maildir,
        "sent",
        _mail("a", in_reply_to="<o@example.com>"),
        _mail("b", fields.pop("date"), **fields),
    )
    assert kept == ["a", "b"]


@pytest.mark.parametrize("first_empty", [True, False])
def test_empty_and_non_empty_body_are_kept(env: tuple[Path, Path], first_empty: bool) -> None:
    ws, maildir = env
    empty, full = _mail("a"), _mail("a", body="hi")
    first, second = (empty, full) if first_empty else (full, empty)
    kept = _import(
        ws,
        maildir,
        "sent",
        first,
        second.replace(b"<a@", b"<b@").replace(D0.encode(), D_NEAR.encode()),
    )
    assert kept == ["a", "b"]


def test_attachment_only_with_same_digest_is_one_message(env: tuple[Path, Path]) -> None:
    ws, maildir = env
    kept = _import(
        ws, maildir, "sent", _mail("a", attachment=b"X"), _mail("b", D_NEAR, attachment=b"X")
    )
    assert kept == ["a"]


def test_attachment_only_with_different_digest_is_kept(env: tuple[Path, Path]) -> None:
    ws, maildir = env
    kept = _import(
        ws, maildir, "sent", _mail("a", attachment=b"X"), _mail("b", D_NEAR, attachment=b"Y")
    )
    assert kept == ["a", "b"]


@pytest.mark.parametrize("body", ["", "hi"])
def test_attachment_mail_is_not_swallowed_by_earlier_plain_mail(
    env: tuple[Path, Path], body: str
) -> None:
    """A plain mail stores no digest; it must not match a mail with attachments."""
    ws, maildir = env
    kept = _import(
        ws,
        maildir,
        "sent",
        _mail("a", body=body),
        _mail("b", D_NEAR, body=body, attachment=b"Y"),
    )
    assert kept == ["a", "b"]


@pytest.mark.parametrize("body", ["", "hi"])
def test_plain_mail_is_not_swallowed_by_earlier_attachment_mail(
    env: tuple[Path, Path], body: str
) -> None:
    ws, maildir = env
    kept = _import(
        ws,
        maildir,
        "sent",
        _mail("a", body=body, attachment=b"Y"),
        _mail("b", D_NEAR, body=body),
    )
    assert kept == ["a", "b"]


def test_inbox_never_collapses_empty_bodies(env: tuple[Path, Path]) -> None:
    """The inbox rules need a body match; an empty fingerprint is not one."""
    ws, maildir = env
    assert _import(ws, maildir, "inbox", _mail("a"), _mail("b", D_NEAR)) == ["a", "b"]


def test_markdown_send_echo_is_not_more_than_text() -> None:
    """The plain+HTML copy of a Markdown send stays dedup-able on its text alone."""
    from email import message_from_bytes, policy

    from gptmail.body_parts import carries_more_than_text

    alternative = EmailMessage()
    alternative.set_content("hi")
    alternative.add_alternative("<p>hi</p>", subtype="html")
    assert not carries_more_than_text(alternative)
    with_file = message_from_bytes(_mail("a", body="hi", attachment=b"X"), policy=policy.default)
    assert carries_more_than_text(with_file)


@pytest.mark.parametrize("plain_body", ["", "hi"])
@pytest.mark.parametrize("attachment_first", [False, True])
@pytest.mark.parametrize("kind", ["attachment", "named-inline", "binary"])
def test_single_part_attachment_dedup(
    env: tuple[Path, Path], plain_body: str, attachment_first: bool, kind: str
) -> None:
    """Single-part files survive plain mail, dedup echoes, and keep new content."""
    from email import message_from_bytes, policy

    ws, maildir = env

    def attached(mid: str, payload: str = "hi") -> bytes:
        msg = message_from_bytes(_mail(mid, body=payload), policy=policy.default)
        if kind == "attachment":
            msg.add_header("Content-Disposition", "attachment", filename="a.txt")
        elif kind == "named-inline":
            msg.set_param("name", "a.txt", header="Content-Type")
            msg.add_header("Content-Disposition", "inline")
        else:
            msg.set_type("application/octet-stream")
        assert not msg.is_multipart()
        return msg.as_bytes()

    messages = [_mail("plain", body=plain_body), attached("file")]
    if attachment_first:
        messages.reverse()
    kept = _import(ws, maildir, "sent", *messages)
    assert kept == ["file", "plain"]

    # Each new delivery gets a fresh AgentEmail instance. Equal-size files have
    # identical omission notes, but different content must still survive.
    kept = _import(
        ws, maildir, "sent", *messages, attached("file-echo"), attached("file-changed", "ho")
    )
    assert kept == ["file", "file-changed", "plain"]


@pytest.mark.parametrize("kind", ["attachment", "named", "named-inline"])
def test_attached_multipart_is_not_a_text_only_echo(env: tuple[Path, Path], kind: str) -> None:
    """An attached MIME document is content even when its leaves are all text."""
    from email import message_from_bytes, policy

    from gptmail.body_parts import carries_more_than_text

    ws, maildir = env
    document = EmailMessage()
    document.set_content("report")
    document.add_alternative("<p>report</p>", subtype="html")
    if kind == "attachment":
        document.add_header("Content-Disposition", "attachment")
    else:
        document.set_param("name", "report.mime", header="Content-Type")
        if kind == "named-inline":
            document.add_header("Content-Disposition", "inline")
    msg = message_from_bytes(_mail("document", D_NEAR), policy=policy.default)
    msg.make_mixed()
    msg.attach(document)

    assert _import(ws, maildir, "sent", _mail("plain"), msg.as_bytes()) == ["document", "plain"]
    assert carries_more_than_text(msg)
