"""Mail content stays readable when it is stored, imported, exported or sent."""

from __future__ import annotations

from email import message_from_bytes, policy
from email.message import EmailMessage
from pathlib import Path
import subprocess

import markdown
import pytest
from gptmail.lib import AgentEmail, _same_stored_message, fix_list_spacing
from gptmail.mail_text import add_notes, as_mime, widen_nested_lists, without_notes

PDF = b"%PDF-1.4\n"


@pytest.fixture
def mail(tmp_path: Path) -> AgentEmail:
    for folder in ("inbox", "sent", "archive", "drafts", "filters"):
        (tmp_path / "ws" / "email" / folder).mkdir(parents=True)
    return AgentEmail(str(tmp_path / "ws"), own_email="test@example.com")


def _message(mid: str, body: str | None = None, **headers: str) -> EmailMessage:
    msg = EmailMessage()
    msg["From"] = "Erik <erik@example.com>"
    msg["To"] = "test@example.com"
    msg["Subject"] = headers.pop("subject", "Möte på fredag")
    msg["Date"] = "Wed, 30 Dec 2026 10:00:00 +0100"
    msg["Message-ID"] = f"<{mid}@example.com>"
    if body is not None:
        msg.set_content(body)
    return msg


def _maildir(root: Path, *messages: bytes) -> Path:
    for folder in ("cur", "new", "tmp"):
        (root / folder).mkdir(parents=True, exist_ok=True)
    for number, raw in enumerate(messages):
        (root / "cur" / f"{number}.host:2,S").write_bytes(raw)
    return root


def _imported(mail: AgentEmail, tmp_path: Path, msg: EmailMessage, how: str) -> str:
    source = _maildir(tmp_path / "source", bytes(msg))
    if how == "sync":
        mail.external_maildir_folders["inbox"] = source
        mail.sync_from_maildir("inbox")
    else:
        assert mail.import_from_maildir(source, "inbox")["success"] == 1
    (stored,) = (mail.email_dir / "inbox").glob("*.md")
    return stored.read_text(encoding="utf-8")


@pytest.mark.parametrize("how", ["sync", "import"])
def test_encoded_mail_is_stored_decoded(mail: AgentEmail, tmp_path: Path, how: str) -> None:
    msg = _message("b64")
    msg.set_content("Hej Bob, vi ses på fredag\n", cte="base64")
    stored = _imported(mail, tmp_path, msg, how)
    assert "Subject: Möte på fredag\n" in stored
    assert stored.endswith("\n\nHej Bob, vi ses på fredag\n")


@pytest.mark.parametrize("how", ["sync", "import"])
def test_a_text_file_sent_as_the_mail_itself_is_named_not_stored(
    mail: AgentEmail, tmp_path: Path, how: str
) -> None:
    """A named text/plain is one file, like a PDF: the stored body is a note, not the file."""
    raw = (
        b"From: Erik <erik@example.com>\n"
        b"To: test@example.com\n"
        b"Subject: log\n"
        b"Date: Wed, 30 Dec 2026 10:00:00 +0100\n"
        b"Message-ID: <log@example.com>\n"
        b'Content-Type: text/plain; charset=utf-8; name="secret.log"\n'
        b'Content-Disposition: attachment; filename="secret.log"\n'
        b"\n"
        b"top secret log contents\n"
    )
    (tmp_path / "ws" / "email" / "inbox").mkdir(parents=True, exist_ok=True)
    source = _maildir(tmp_path / "source", raw)
    if how == "sync":
        mail.external_maildir_folders["inbox"] = source
        mail.sync_from_maildir("inbox")
    else:
        assert mail.import_from_maildir(source, "inbox")["success"] == 1
    (stored,) = (mail.email_dir / "inbox").glob("*.md")
    body = stored.read_text(encoding="utf-8").partition("\n\n")[2]
    assert body == "[attachment not stored: secret.log, text/plain, 24 bytes]\n"
    assert "top secret" not in body


def test_import_gives_mail_without_an_id_one_and_refuses_other_files(
    mail: AgentEmail, tmp_path: Path
) -> None:
    msg = _message("x", "From a scanner\n")
    del msg["Message-ID"]
    source = _maildir(tmp_path / "source", bytes(msg), b"\njust some text\n")
    result = mail.import_from_maildir(source, "inbox")
    assert (result["success"], result["failed"]) == (1, 1)
    assert mail.import_from_maildir(source, "inbox")["skipped"] == 1


@pytest.mark.parametrize("how", ["sync", "import"])
def test_left_out_parts_are_named(mail: AgentEmail, tmp_path: Path, how: str) -> None:
    msg = _message("files", "See attached.\n")
    msg.add_alternative("<p>See attached.</p>", subtype="html")
    msg.add_attachment(PDF, maintype="application", subtype="pdf", filename="inv\x07 [1].pdf")
    msg.add_attachment(_message("inner", "secret text\n", subject="Old thread"))
    msg.add_attachment(b"sig", maintype="application", subtype="pgp-signature", filename="s.asc")
    body = _imported(mail, tmp_path, msg, how).partition("\n\n")[2]
    text, notes = body.split("\n\n")
    assert text == "See attached."
    first, second = notes.strip().split("\n")
    assert first == "[attachment not stored: inv [1].pdf, application/pdf, 9 bytes]"
    assert second.startswith("[forwarded message not stored: Old thread, message/rfc822, ")
    assert "secret text" not in body


def test_forwarded_mail_in_an_unknown_charset_is_not_lost(mail: AgentEmail, tmp_path: Path) -> None:
    msg = _message("fwd", "FYI\n")
    inner = _message("inner", "hej\n", subject="Old thread")
    inner.replace_header("Content-Type", "text/plain; charset=unknown-8bit")
    inner.set_payload("hej \udce5\n")
    msg.add_attachment(inner)
    raw = bytes(msg)
    source = _maildir(tmp_path / "source", raw)
    mail.external_maildir_folders["inbox"] = source
    mail.sync_from_maildir("inbox")
    (stored,) = (mail.email_dir / "inbox").glob("*.md")
    assert "[forwarded message not stored: Old thread, message/rfc822" in stored.read_text()


def test_a_mail_that_is_only_a_file_is_not_stored_as_text(mail: AgentEmail, tmp_path: Path) -> None:
    msg = _message("scan")
    msg.set_content(PDF, maintype="application", subtype="pdf", filename="scan.pdf")
    body = _imported(mail, tmp_path, msg, "sync").partition("\n\n")[2]
    assert body == "[attachment not stored: scan.pdf, application/pdf, 9 bytes]\n"


def test_plain_and_html_of_the_same_text_get_no_note(mail: AgentEmail, tmp_path: Path) -> None:
    msg = _message("both", "Hello\n")
    msg.add_alternative("<p>Hello</p>", subtype="html")
    assert "not stored" not in _imported(mail, tmp_path, msg, "sync")


def test_a_calendar_rendering_is_named_not_dropped_silently(
    mail: AgentEmail, tmp_path: Path
) -> None:
    """multipart/alternative(plain, html, calendar): the invite is a part left out."""
    msg = _message("invite", "Come to the meeting.\n")
    msg.add_alternative("<p>Come to the meeting.</p>", subtype="html")
    calendar = "BEGIN:VCALENDAR\nBEGIN:VEVENT\nSUMMARY:Meeting\nEND:VEVENT\nEND:VCALENDAR\n"
    msg.add_alternative(calendar, subtype="calendar")
    body = _imported(mail, tmp_path, msg, "sync").partition("\n\n")[2]
    assert body == (
        "Come to the meeting.\n"
        "\n"
        "[attachment not stored: no name, text/calendar, "
        f"{len(calendar)} bytes]\n"
    )


def test_a_mail_with_a_multipart_header_and_no_boundary_keeps_its_text(
    mail: AgentEmail, tmp_path: Path
) -> None:
    raw = (
        b"From: Erik <erik@example.com>\n"
        b"To: test@example.com\n"
        b"Subject: Broken\n"
        b"Date: Wed, 30 Dec 2026 10:00:00 +0100\n"
        b"Message-ID: <broken@example.com>\n"
        b"Content-Type: multipart/mixed\n"
        b"\n"
        b"This is what the mail said, before the header lost its boundary.\n"
    )
    source = _maildir(tmp_path / "source", raw)
    mail.external_maildir_folders["inbox"] = source
    mail.sync_from_maildir("inbox")
    (stored,) = (mail.email_dir / "inbox").glob("*.md")
    body = stored.read_text(encoding="utf-8").partition("\n\n")[2]
    assert body == "This is what the mail said, before the header lost its boundary.\n"


def test_an_html_rendering_with_pictures_is_not_an_attachment(
    mail: AgentEmail, tmp_path: Path
) -> None:
    """Apple Mail and Thunderbird: alternative(plain, related(html, picture))."""
    msg = _message("apple", "Hello\n")
    msg.add_alternative("<p>Hello <img src='cid:a'></p>", subtype="html")
    html = msg.get_payload()[1]  # type: ignore[index]
    html.add_related(b"png", maintype="image", subtype="png", cid="<a>", filename="logo.png")
    body = _imported(mail, tmp_path, msg, "sync").partition("\n\n")[2]
    assert body == "Hello\n\n[attachment not stored: logo.png, image/png, 3 bytes]\n"


@pytest.mark.parametrize("folder", ["inbox", "sent"])
def test_a_redelivery_of_a_mail_stored_before_the_notes_is_skipped(
    mail: AgentEmail, tmp_path: Path, folder: str
) -> None:
    def deliver(number: int, pdf: bytes) -> int:
        msg = _message(f"m{number}", "See attached.\n")
        msg.add_attachment(pdf, maintype="application", subtype="pdf", filename="a.pdf")
        source = _maildir(tmp_path / f"s{number}", bytes(msg))
        # A new delivery has a new file name; the same one counts as synced.
        (source / "cur" / "0.host:2,S").rename(source / "cur" / f"{number}.host:2,S")
        mail.external_maildir_folders[folder] = source
        mail.sync_from_maildir(folder)
        return len(list((mail.email_dir / folder).glob("*.md")))

    assert deliver(1, PDF) == 1
    (stored,) = (mail.email_dir / folder).glob("*.md")
    text = stored.read_text()
    assert "not stored" in text
    stored.write_text(without_notes(text) + "\n")
    mail.__dict__.pop("_message_index_cache", None)
    assert deliver(2, PDF) == 1
    assert deliver(3, b"%PDF another") == 2  # same text, different file


@pytest.mark.parametrize("html_only", [False, True])
def test_exported_mail_can_be_imported_into_another_folder(
    mail: AgentEmail, tmp_path: Path, html_only: bool
) -> None:
    msg = _message("trip", None if html_only else "Hej på dig\n")
    if html_only:
        msg.set_content("<p>Hej på dig</p>\n", subtype="html")
    msg.add_attachment(PDF, maintype="application", subtype="pdf", filename="a.pdf")
    stored = _imported(mail, tmp_path, msg, "sync")
    mail.export_to_maildir("inbox", tmp_path / "out")
    (exported,) = (tmp_path / "out" / "cur").iterdir()
    assert mail.import_from_maildir(tmp_path / "out", "archive")["success"] == 1
    (copy,) = (mail.email_dir / "archive").glob("*.md")
    assert copy.read_text(encoding="utf-8") == stored  # the original's headers, too

    # The same export with only its body changed keeps the Message-ID. Each
    # import must be refused and leave every stored mail byte-for-byte as it was.
    originals = {
        path: path.read_bytes()
        for folder in ("inbox", "archive")
        for path in (mail.email_dir / folder).glob("*.md")
    }
    assert len(originals) == 2
    edited = exported.read_bytes().replace(b"Hej", b"Nej")
    assert edited != exported.read_bytes()
    _maildir(tmp_path / "edited")
    (tmp_path / "edited" / "cur" / "0.host:2,S").write_bytes(edited)
    # Only the body differs, so a refusal can come from nothing else.
    before, after = (
        message_from_bytes(raw, policy=policy.default) for raw in (exported.read_bytes(), edited)
    )
    assert before.items() == after.items()
    assert before.get_payload(decode=True) != after.get_payload(decode=True)
    # "inbox" holds the original under this very file name; "sent" has no such
    # file, so only the comparison with the other folders' copies can refuse it.
    for target in ("inbox", "sent"):
        result = mail.import_from_maildir(tmp_path / "edited", target)
        assert (result["success"], result["failed"], result["skipped"]) == (0, 0, 1), target
        assert {path: path.read_bytes() for path in originals} == originals, target
    assert not list((mail.email_dir / "sent").glob("*.md"))
    assert len(list((mail.email_dir / "inbox").glob("*.md"))) == 1


@pytest.mark.parametrize("how", ["sync", "import"])
@pytest.mark.parametrize("attached", [False, True])
def test_note_looking_body_does_not_shadow_an_empty_stored_mail(
    mail: AgentEmail, tmp_path: Path, how: str, attached: bool
) -> None:
    note = "[attachment not stored: a.pdf, application/pdf, 9 bytes]\n"
    msg = _message("literal-note", note)
    msg.make_mixed()
    if attached:
        msg.add_attachment(PDF, maintype="application", subtype="pdf", filename="a.pdf")
    stored = _imported(mail, tmp_path, msg, "sync")
    (original,) = (mail.email_dir / "inbox").glob("*.md")
    empty = stored.partition("\n\n")[0] + "\n\n"
    original.write_text(empty, encoding="utf-8")
    source = _maildir(tmp_path / "second", bytes(msg))
    if how == "sync":
        mail.external_maildir_folders["sent"] = source
        mail.sync_from_maildir("sent")
    else:
        assert mail.import_from_maildir(source, "sent")["skipped"] == 1
    assert not list((mail.email_dir / "sent").glob("*.md"))
    assert original.read_text(encoding="utf-8") == empty


@pytest.mark.parametrize("how", ["sync", "import"])
def test_a_legacy_copy_without_generated_notes_can_still_overlap_folders(
    mail: AgentEmail, tmp_path: Path, how: str
) -> None:
    msg = _message("legacy-copy", "See attached.\n")
    msg.add_attachment(PDF, maintype="application", subtype="pdf", filename="a.pdf")
    stored = _imported(mail, tmp_path, msg, "sync")
    (original,) = (mail.email_dir / "inbox").glob("*.md")
    original.write_text(without_notes(stored) + "\n", encoding="utf-8")
    source = _maildir(tmp_path / "second", bytes(msg))
    if how == "sync":
        mail.external_maildir_folders["sent"] = source
        mail.sync_from_maildir("sent")
    else:
        assert mail.import_from_maildir(source, "sent")["success"] == 1
    # Both copies must still be archivable: the old copy is not rewritten just
    # because a new delivery can describe its attachments.
    mail.archive("<legacy-copy@example.com>")
    mail.archive("<legacy-copy@example.com>")
    assert not list((mail.email_dir / "sent").glob("*.md"))
    (archived,) = (mail.email_dir / "archive").glob("*.md")
    assert archived.read_text(encoding="utf-8") == without_notes(stored) + "\n"


def test_a_note_looking_body_is_not_deduplicated_as_an_empty_sent_mail(
    mail: AgentEmail, tmp_path: Path
) -> None:
    for number, body in enumerate(
        ["", "[attachment not stored: a.pdf, application/pdf, 9 bytes]\n"]
    ):
        msg = _message(f"literal-{number}", body)
        msg.make_mixed()
        source = _maildir(tmp_path / f"delivery-{number}", bytes(msg))
        (source / "cur" / "0.host:2,S").rename(source / "cur" / f"{number}.host:2,S")
        mail.external_maildir_folders["sent"] = source
        mail.sync_from_maildir("sent")
    assert len(list((mail.email_dir / "sent").glob("*.md"))) == 2


def test_stored_text_alone_cannot_prove_that_gptmail_added_notes() -> None:
    note = "[attachment not stored: a.pdf, application/pdf, 9 bytes]"
    old = "Subject: s\n\nSee attached.\n"
    new = "Subject: s\n\n" + add_notes("See attached.\n", [note])
    assert not _same_stored_message(old, new)
    assert not _same_stored_message(old.replace("See", "Do not see"), new)
    # Only lines at the end, in our form.
    assert without_notes(f"{note} is what it said") == f"{note} is what it said"


@pytest.mark.parametrize(
    ("content_type", "body", "subtype"),
    [
        ('text/plain; charset="iso-8859-1"', "Vi ses på mötet\n", "plain"),
        ('multipart/alternative; boundary="b"', "Vi ses på mötet\n", "plain"),
        ('multipart/alternative; boundary="b"', "Hello\n--bogus\nStill here\n", "plain"),
        ('multipart/alternative; boundary="b"', "Hello\n--b extra\nStill here\n", "plain"),
        (
            "message/rfc822\nX-Gptmail-Mime-Digest: 0",
            "[forwarded message not stored: s, message/rfc822]\n",
            "plain",
        ),
        ('multipart/alternative; boundary="b"', "<div>på mötet</div>\n", "html"),
        ("text/html", "<!-- a --> " * 5000 + "<p>x</p>\n", "html"),
        # A mail typed as one text part keeps that part's subtype: the body is
        # the same text it was, whether or not a sniff agrees with the sender.
        ("text/html", "<!-- a --> " * 5000 + "text\n", "html"),
        ("text/html", "Vi ses på mötet<br>och igen\n", "html"),
        ("text/plain", "<a@example.com> wrote about mötet\n", "plain"),
        ("text/plain", "<div>quoted</div>\n", "plain"),
    ],
)
@pytest.mark.parametrize("folder", ["inbox", "sent", "archive"])
def test_exported_mail_is_readable(
    mail: AgentEmail, tmp_path: Path, content_type: str, body: str, subtype: str, folder: str
) -> None:
    head = (
        f"MIME-Version: 1.0\nSubject: S\nMessage-ID: <e@example.com>\nContent-Type: {content_type}"
    )
    (mail.email_dir / folder / "e.md").write_text(f"{head}\n\n{body}", encoding="utf-8")
    mail.export_to_maildir(folder, tmp_path / "out")
    (exported,) = (tmp_path / "out" / "cur").iterdir()
    msg = message_from_bytes(exported.read_bytes(), policy=policy.default)
    assert msg.get_content_type() == f"text/{subtype}"
    assert msg.get_content() == body
    assert len(msg.get_all("Content-Type")) == len(msg.get_all("MIME-Version")) == 1


def test_the_title_of_a_forwarded_mail_does_not_make_a_person_a_robot(
    mail: AgentEmail, tmp_path: Path
) -> None:
    msg = _message("asks", "Please investigate this.\n", subject="Strange mail")
    msg.add_attachment(_message("inner", "text\n", subject="Do not reply to this email"))
    body = _imported(mail, tmp_path, msg, "sync").partition("\n\n")[2]
    assert "Do not reply to this email" in body
    assert not mail._is_notification_email("Strange mail", body, "erik@example.com")
    robot = "This is an automated message.\n\n[attachment not stored: a.pdf, application/pdf]\n"
    assert mail._is_notification_email("Report", robot, "erik@example.com")


@pytest.mark.parametrize("subtype", ["html", "plain"])
def test_a_file_name_is_text_in_an_html_mail(
    mail: AgentEmail, tmp_path: Path, subtype: str
) -> None:
    msg = _message("markup")
    msg.set_content("Hello<br>World\n", subtype=subtype)
    msg.add_attachment(PDF, maintype="application", subtype="pdf", filename="<b>a&b</b>.pdf")
    body = _imported(mail, tmp_path, msg, "sync").partition("\n\n")[2]
    name = "&lt;b&gt;a&amp;b&lt;/b&gt;.pdf" if subtype == "html" else "<b>a&b</b>.pdf"
    assert f"[attachment not stored: {name}, application/pdf" in body


def test_a_file_name_is_text_when_the_mail_is_one_html_file(
    mail: AgentEmail, tmp_path: Path
) -> None:
    msg = _message("page")
    msg.set_content("<p>x</p>", subtype="html", filename="<b>r</b>.html", disposition="attachment")
    body = _imported(mail, tmp_path, msg, "sync").partition("\n\n")[2]
    assert body.startswith("[attachment not stored: &lt;b&gt;r&lt;/b&gt;.html, text/html")


def test_a_mail_that_is_only_a_forwarded_message_exports_its_note(
    mail: AgentEmail, tmp_path: Path
) -> None:
    msg = _message("only")
    msg.set_content(_message("inner", "text\n", subject="Old thread"))
    stored = _imported(mail, tmp_path, msg, "sync")
    mail.export_to_maildir("inbox", tmp_path / "out")
    (exported,) = (tmp_path / "out" / "cur").iterdir()
    parsed = message_from_bytes(exported.read_bytes(), policy=policy.default)
    assert parsed.get_content_type() == "text/plain"
    assert parsed.get_content() == stored.partition("\n\n")[2]
    assert "Old thread" in parsed.get_content()


def test_text_that_quotes_its_own_boundary_is_exported_whole(
    mail: AgentEmail, tmp_path: Path
) -> None:
    text = "Intro\n--b\nContent-Type: text/plain\n\nHidden\n--b--\n"
    msg = _message("quotes")
    msg.set_content(text, cte="base64")
    msg.make_mixed(boundary="b")
    _imported(mail, tmp_path, msg, "sync")
    mail.export_to_maildir("inbox", tmp_path / "out")
    (exported,) = (tmp_path / "out" / "cur").iterdir()
    parsed = message_from_bytes(exported.read_bytes(), policy=policy.default)
    assert parsed.get_content_type() == "text/plain"
    assert parsed.get_content() == text


@pytest.mark.parametrize("how", ["sync", "import"])
@pytest.mark.parametrize(
    ("subtype", "body"),
    [("html", "Hello<br>World\n"), ("plain", "<a@example.com> wrote:\n\nHello\n")],
)
def test_a_mail_with_an_attachment_is_exported_as_the_type_it_had(
    mail: AgentEmail, tmp_path: Path, how: str, subtype: str, body: str
) -> None:
    msg = _message("typed")
    msg.set_content(body, subtype=subtype)
    msg.add_attachment(b"%PDF-1.4", maintype="application", subtype="pdf", filename="a.pdf")
    stored = _imported(mail, tmp_path, msg, how)
    mail.export_to_maildir("inbox", tmp_path / "out")
    (exported,) = (tmp_path / "out" / "cur").iterdir()
    parsed = message_from_bytes(exported.read_bytes(), policy=policy.default)
    assert parsed.get_content_type() == f"text/{subtype}"
    assert parsed.get_content().startswith(body)
    # Reading the export back finds the stored original.
    mail.import_from_maildir(tmp_path / "out", "archive")
    (copy,) = (mail.email_dir / "archive").glob("*.md")
    assert copy.read_text(encoding="utf-8") == stored


@pytest.mark.parametrize("folder", ["sent", "archive"])
def test_locally_sent_markdown_exports_readably_and_round_trips(
    mail: AgentEmail, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, folder: str
) -> None:
    monkeypatch.setenv("EMAIL_SEND_ALLOWLIST", "reader@example.com")
    monkeypatch.setattr(mail, "_validate_msmtp_config", lambda: True)
    monkeypatch.setattr(mail, "_guard_email_outbound", lambda body: None)
    deliveries = []

    def deliver(command, **kwargs):
        deliveries.append(kwargs["input"])
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(subprocess, "run", deliver)
    mid = mail.compose("reader@example.com", "Notes", "# Heading\n\n- item")
    mail.send(mid)
    assert len(deliveries) == 1
    if folder == "archive":
        mail.archive(mid)
    (stored,) = (mail.email_dir / folder).glob("*.md")
    original = stored.read_text(encoding="utf-8")
    mail.export_to_maildir(folder, tmp_path / "out")
    (exported,) = (tmp_path / "out" / "cur").iterdir()
    msg = message_from_bytes(exported.read_bytes(), policy=policy.default)
    assert msg.get_content_type() == "text/plain"
    assert msg.get_content().startswith("# Heading\n\n- item\n")
    target = "archive" if folder == "sent" else "sent"
    assert mail.import_from_maildir(tmp_path / "out", target)["success"] == 1
    (copy,) = (mail.email_dir / target).glob("*.md")
    assert copy.read_text(encoding="utf-8") == original


def test_a_draft_is_exported_as_the_markdown_it_is(mail: AgentEmail, tmp_path: Path) -> None:
    """``compose`` writes drafts as Markdown under ``text/html``, so the export
    describes the body instead of repeating that header: mutt reads the text."""
    stored = (
        "MIME-Version: 1.0\nSubject: S\nMessage-ID: <d@example.com>\n"
        "Content-Type: text/html; charset=utf-8\n\n# På mötet\n\n- ett\n"
    )
    (mail.email_dir / "drafts" / "d.md").write_text(stored, encoding="utf-8")
    mail.export_to_maildir("drafts", tmp_path / "out")
    (exported,) = (tmp_path / "out" / "cur").iterdir()
    msg = message_from_bytes(exported.read_bytes(), policy=policy.default)
    assert msg.get_content_type() == "text/plain"
    assert msg.get_content() == "# På mötet\n\n- ett\n"


@pytest.mark.parametrize(
    "raw",
    [
        "Subject: s\nContent-Type: text/plain;\n charset=utf-8\n"
        "Content-Transfer-Encoding: base64\n\nSGVq\n",
        'Subject: s\nContent-Type: multipart/mixed;\n boundary="b"\n\n'
        "--b\nContent-Type: text/plain\n\nHej\n--b--\n",
        "Subject: s\nContent-Type: message/rfc822\n\nSubject: inner\n\nHej\n",
    ],
)
def test_mail_kept_as_it_came_is_exported_unchanged(raw: str) -> None:
    assert as_mime(raw) == raw


def test_a_mail_stored_with_crlf_line_endings_keeps_its_text_in_the_body() -> None:
    """``receive`` keeps CRLF mail; its blank line is ``\\r\\n\\r\\n``, not ``\\n\\n``."""
    raw = (
        "From: a@example.com\r\nTo: b@example.com\r\nSubject: raw\r\n"
        "Content-Type: text/plain; charset=utf-8\r\n\r\n"
        "Hello there.\r\nSecond line.\r\n"
    )
    exported = as_mime(raw)
    head, separator, body = exported.partition("\n\n")
    assert separator == "\n\n"
    assert body == "Hello there.\r\nSecond line.\r\n"
    assert head.count("From:") == 1 and head.count("Content-Type:") == 1
    msg = message_from_bytes(exported.encode(), policy=policy.default)
    assert msg["Subject"] == "raw"
    assert msg.get_content() == "Hello there.\r\nSecond line.\r\n"


def _html(text: str) -> str:
    html = markdown.markdown(
        widen_nested_lists(fix_list_spacing(text)), extensions=["extra", "codehilite", "sane_lists"]
    )
    return "".join(html.split())


@pytest.mark.parametrize("unit", [2, 3, 4])
def test_nested_lists_keep_their_levels(unit: int) -> None:
    one, two = " " * unit, " " * 2 * unit
    html = _html(f"Food:\n- fruit\n{one}- apple\n{two}- red\n{one}- pear\n- bread\n")
    assert html == (
        "<p>Food:</p><ul><li>fruit<ul><li>apple<ul><li>red</li></ul></li><li>pear</li></ul></li>"
        "<li>bread</li></ul>"
    )


def test_numbered_list_with_bullets_under_it() -> None:
    html = _html("1. one\n   - a\n   - b\n2. two\n")
    assert html == "<ol><li>one<ul><li>a</li><li>b</li></ul></li><li>two</li></ol>"


@pytest.mark.parametrize(
    "text",
    [
        "```\n- a\n  - b\n```\n",
        "Code:\n\n    - a\n      - b\n",
        "- a\n- b\n\nText\n",
    ],
)
def test_other_text_is_left_alone(text: str) -> None:
    assert widen_nested_lists(text) == text


@pytest.mark.parametrize(
    ("text", "code"),
    [
        ("- item\n\n        - literal\n", "- literal"),
        ("- item\n\n      - literal\n", "- literal"),
        (
            "1. item\n\n       - one\n         - two\n\n       - three\n",
            "- one\n  - two\n\n- three",
        ),
        ("- a\n  - b\n\n        - literal\n  - c\n", "- literal"),
        ("- item\n\n        for x in y:\n            - x\n", "for x in y:\n    - x"),
    ],
)
def test_an_indented_code_block_in_a_list_stays_code(text: str, code: str) -> None:
    html = markdown.markdown(widen_nested_lists(text), extensions=["sane_lists"])
    assert f"<pre><code>{code}\n</code></pre>" in html


def test_an_item_right_after_a_code_block_is_an_item() -> None:
    html = _html("- a\n  - b\n\n        - literal\n  - c\n- d\n")
    assert html.count("<li>") == 4 and html.count("literal") == 1


def test_a_loose_nested_list_is_not_code() -> None:
    assert _html("- a\n\n  - b\n\n    - c\n").count("<ul>") == 3
    assert _html("1. a\n\n    - b\n") == "<ol><li><p>a</p><ul><li>b</li></ul></li></ol>"
