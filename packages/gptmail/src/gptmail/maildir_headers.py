"""Preserve sender syntax and evidence when importing maildir messages."""

import re
import unicodedata
from email.errors import ObsoleteHeaderDefect, UndecodableBytesDefect
from email.message import Message
from email.policy import default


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
