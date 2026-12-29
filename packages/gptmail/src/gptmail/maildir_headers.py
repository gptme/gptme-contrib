"""Preserve sender syntax and evidence when importing maildir messages."""

import hashlib
import re
import unicodedata
from collections.abc import Iterable
from email.errors import InvalidHeaderDefect, ObsoleteHeaderDefect, UndecodableBytesDefect
from email.message import EmailMessage, Message
from email.policy import EmailPolicy, default
from pathlib import Path
from typing import Any, cast

# Set at import on a mail with nothing else to tell two deliveries of it apart.
DELIVERY_HEADER = "X-Gptmail-Delivery"


class _UnparsedHeader(str):
    """A header value the parser gave up on: its text, and a defect to say so."""

    defects = (InvalidHeaderDefect("header cannot be parsed"),)


class _ImportPolicy(EmailPolicy):
    """``email.policy.default``, but a header that breaks the parser stays readable.

    ``From: name@`` raises IndexError in the standard library, which made the
    import drop the whole mail.
    """

    def header_fetch_parse(self, name: str, value: str) -> Any:
        try:
            return super().header_fetch_parse(name, value)
        except Exception:
            raw = value.encode("utf-8", errors="surrogateescape")
            return _UnparsedHeader(raw.decode("utf-8", errors="replace"))


IMPORT_POLICY = cast("EmailPolicy[EmailMessage]", _ImportPolicy())


def generated_message_id(message: Message, raw: bytes, delivery: str = "") -> str:
    """A Message-ID for a mail that came without one, the same in each run.

    ``Received`` is part of it: a device that sends the same text again, without
    a Date, has sent a second mail. ``delivery`` tells apart two such mails that
    have no ``Received`` either.
    """
    names = ("received", "from", "to", "date", "subject")
    fields = [f"{k.lower()}:{v}" for k, v in message.raw_items() if k.lower() in names]
    if delivery:
        fields.append(f"delivery:{delivery}")
    body = raw.replace(b"\r\n", b"\n").partition(b"\n\n")[2]
    head = "\n".join(fields).replace("\r\n", "\n").encode("utf-8", errors="surrogateescape")
    digest = hashlib.sha256(hashlib.sha256(head).digest() + body).hexdigest()
    return f"<no-id-{digest[:32]}@gptmail.invalid>"


def has_delivery_time(message: Message) -> bool:
    """Whether a repeat of this mail would differ in ``Received`` or ``Date``."""
    return any(k.lower() in ("received", "date") and v.strip() for k, v in message.raw_items())


def delivery_key(folder: str, filename: str) -> str:
    """Names one delivery to a maildir, whatever its flags or mbsync UID are now.

    ``;`` and ``!`` replace ``:`` before the flags where filenames cannot have it.
    """
    unique = re.split(r"[:;!]2,|,U=", filename, maxsplit=1)[0]
    digest = hashlib.sha256(unique.encode("utf-8", errors="surrogateescape")).hexdigest()
    return f"{folder}/{digest[:16]}"


def without_delivery(header_lines: Iterable[str]) -> list[str]:
    return [line for line in header_lines if not line.startswith(f"{DELIVERY_HEADER}: ")]


def is_repeat_delivery(stored: Iterable[Path], delivery: str) -> bool:
    """Whether an undated mail with this text is stored from another delivery.

    Only within one folder: Gmail's Inbox and All Mail hold the same mail under
    two filenames.

    ``stored`` are the places where the mail may be. Mail stored before the
    delivery was recorded counts as the same: importing it again would have an
    answered mail answered twice.
    """
    for path in stored:
        if path.is_file():
            head = path.read_text(encoding="utf-8").partition("\n\n")[0]
            for line in head.split("\n"):
                if line.startswith(f"{DELIVERY_HEADER}: "):
                    known = line.partition(": ")[2].strip()
                    return known != delivery and known.split("/")[0] == delivery.split("/")[0]
            return False
    return False


def _is_harmless(defect: Exception) -> bool:
    return isinstance(defect, ObsoleteHeaderDefect) and str(defect) == "period in 'phrase'"


def _utf8_text(value: str) -> str | None:
    """Decode raw UTF-8 header bytes (RFC 6532) carried as surrogate escapes.

    Returns None unless the bytes are valid UTF-8 without control or
    line-separator characters, so the stored line cannot be split.
    """
    try:
        text = value.encode("utf-8", errors="surrogateescape").decode("utf-8")
    except UnicodeError:
        return None
    if any(
        (unicodedata.category(ch) in {"Cc", "Zl", "Zp"} and ch not in "\t\r\n")
        or unicodedata.bidirectional(ch)
        in {"LRE", "RLE", "LRO", "RLO", "PDF", "LRI", "RLI", "FSI", "PDI"}
        for ch in text
    ):
        return None
    return text


def imported_from_headers(message: Message) -> list[str]:
    """Return storage lines without repairing a defective sender into admission."""
    # Validate the original parsed header: unfolding malformed mailbox syntax
    # before validation could repair it into an admissible sender.
    parsed_from = message["From"]
    unsafe_defects = [
        defect for defect in getattr(parsed_from, "defects", ()) if not _is_harmless(defect)
    ]
    originals = [value for name, value in message.raw_items() if name.lower() == "from"]
    if (
        len(originals) == 1
        and unsafe_defects
        and all(isinstance(defect, UndecodableBytesDefect) for defect in unsafe_defects)
        and (text := _utf8_text(originals[0])) is not None
    ):
        # Raw UTF-8 (RFC 6532) is not ambiguous syntax: validate the decoded
        # original, before unfolding, with every other check unchanged.
        reparsed = default.header_fetch_parse("From", text)
        reparsed_defects = [defect for defect in reparsed.defects if not _is_harmless(defect)]
        # The parser flags non-ASCII local parts, but not every non-ASCII domain.
        if not reparsed_defects and all(addr.addr_spec.isascii() for addr in reparsed.addresses):
            unsafe_defects = []
            originals = [text]
    raw_from = [
        # Unfold without adding whitespace to quoted local parts, then sanitize
        # remaining line breaks so they cannot forge markdown header lines.
        re.sub(r"[\r\n]+", " ", re.sub(r"(?:\r\n|\r|\n)(?=[ \t])", "", value))
        for value in originals
    ]
    if len(raw_from) != 1 or unsafe_defects:
        # Retain original evidence, but no admissible sender. Never join
        # duplicate fields: quotes can balance across them into one mailbox.
        return [
            "X-Original-From: " + value.encode("utf-8", errors="backslashreplace").decode("utf-8")
            for value in raw_from
        ] + ["From: "]
    return [f"From: {raw_from[0]}"]
