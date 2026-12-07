"""Preserve sender syntax and evidence when importing maildir messages."""

import re
from email.errors import ObsoleteHeaderDefect
from email.message import Message


def imported_from_headers(message: Message) -> list[str]:
    """Return storage lines without repairing a defective sender into admission."""
    # Validate the original parsed header: unfolding malformed mailbox syntax
    # before validation could repair it into an admissible sender.
    parsed_from = message["From"]
    unsafe_defects = [
        defect
        for defect in getattr(parsed_from, "defects", ())
        if not (isinstance(defect, ObsoleteHeaderDefect) and str(defect) == "period in 'phrase'")
    ]
    raw_from = [
        # Unfold without adding whitespace to quoted local parts, then sanitize
        # remaining line breaks so they cannot forge markdown header lines.
        re.sub(r"[\r\n]+", " ", re.sub(r"(?:\r\n|\r|\n)(?=[ \t])", "", value))
        for name, value in message.raw_items()
        if name.lower() == "from"
    ]
    if len(raw_from) != 1 or unsafe_defects:
        # Retain original evidence, but no admissible sender. Never join
        # duplicate fields: quotes can balance across them into one mailbox.
        return [
            "X-Original-From: " + value.encode("utf-8", errors="backslashreplace").decode("utf-8")
            for value in raw_from
        ] + ["From: "]
    return [f"From: {raw_from[0]}"]
