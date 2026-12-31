"""Keep the content of a mail readable when it changes form.

Stored mail is text: decoded headers, a blank line, one decoded body.
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from email import message_from_string
from email.message import Message

from gptmail.body_parts import body_parts, is_attached

_SIGNATURES = {
    "application/pgp-signature",
    "application/pkcs7-signature",
    "application/x-pkcs7-signature",
}
_NOTE = r"\[(?:attachment|forwarded message) not stored: [^\n]*\]"
_NOTES_AT_END = re.compile(rf"(?:\A|\n\n){_NOTE}(?:\n{_NOTE})*\n?\Z")


def _leaves(part: Message, *, rendering: bool = False) -> Iterator[Message]:
    """Parts without parts of their own, except other renderings of the same text."""
    payload = part.get_payload()
    if (
        isinstance(payload, list)
        and part.get_content_maintype() == "multipart"
        and not is_attached(part)
    ):
        rendering = rendering or part.get_content_subtype() == "alternative"
        for child in payload:
            if isinstance(child, Message):
                yield from _leaves(child, rendering=rendering)
    elif not (
        rendering
        and part.get_content_type() in ("text/plain", "text/html")
        and not is_attached(part)
    ):
        yield part


def _size(part: Message) -> int:
    payload = part.get_payload(decode=True)
    if isinstance(payload, bytes):
        return len(payload)
    try:
        inner = part.get_payload()
        return sum(len(m.as_bytes()) for m in inner if isinstance(m, Message))
    except (UnicodeError, ValueError, LookupError, KeyError, AttributeError, TypeError):
        return 0  # malformed; the note then leaves the size out


def _one_line(value: object) -> str:
    """The sender chose this text: printable, on one line, and short."""
    text = "".join(c if c.isprintable() else " " for c in str(value))
    text = " ".join(text.split())
    return text if len(text) <= 120 else text[:119] + "…"


def not_stored_notes(msg: Message) -> list[str]:
    """One line for each part of ``msg`` that its stored text leaves out."""
    kept = {id(part) for part in body_parts(msg)}
    notes = []
    for part in _leaves(msg):
        ctype = part.get_content_type()
        if id(part) in kept or ctype in _SIGNATURES:
            continue
        kind, name = "attachment", part.get_filename()
        if ctype in ("message/rfc822", "message/global"):
            inner = part.get_payload()
            if isinstance(inner, list) and inner and isinstance(inner[0], Message):
                kind = "forwarded message"
                name = inner[0]["Subject"] or name
        size = _size(part)
        details = [_one_line(name or "no name"), _one_line(ctype)]
        if size:
            details.append(f"{size:,} bytes")
        notes.append(f"[{kind} not stored: {', '.join(details)}]")
    return notes


def add_notes(body: str, notes: list[str]) -> str:
    if not notes:
        return body
    text = body.rstrip()
    return (f"{text}\n\n" if text else "") + "\n".join(notes) + "\n"


def without_notes(body: str) -> str:
    """``body`` as versions stored it that left parts out without a word."""
    return _NOTES_AT_END.sub("", body)


_HTML_START = re.compile(
    r"<(?:!doctype\s+html|html|head|body|meta|style|title|div|p|table|span|"
    r"font|center|br|h[1-6]|ul|ol|a|b|img)(?=[\s>/])",
    re.IGNORECASE,
)
_BODY_FORMAT_HEADERS = ("mime-version:", "content-type:", "content-transfer-encoding:")


def _looks_like_html(body: str) -> bool:
    start = 0
    while True:
        while start < len(body) and body[start].isspace():
            start += 1
        if not body.startswith("<!--", start):
            return bool(_HTML_START.match(body, start))
        end = body.find("-->", start)
        if end < 0:
            return False
        start = end + 3


def _split_head(stored: str) -> tuple[str, str, str]:
    """Header block, the blank line after it, and the body.

    A mail kept as it arrived still has CRLF line endings, so the blank line is
    ``\\r\\n\\r\\n`` and splitting on ``\\n\\n`` would put the whole mail in the head.
    """
    found = [(stored.find(sep), sep) for sep in ("\r\n\r\n", "\n\n")]
    positions = [(position, sep) for position, sep in found if position >= 0]
    if not positions:
        return stored, "", ""
    position, separator = min(positions)
    return stored[:position], separator, stored[position + len(separator) :]


def as_mime(stored: str, *, markdown_body: bool = False) -> str:
    """A stored mail with headers that describe the text it now has.

    The stored ``Content-Type`` is the original's. ``gptmail receive`` keeps a mail
    as it came, still encoded, and such a mail is returned unchanged.

    A mail the original typed as one text part keeps that part's subtype: the
    body is the same text it was. Only drafts are written by gptmail itself as
    Markdown under ``text/html``, so ``markdown_body`` says to describe what the
    body is rather than repeat that header.
    """
    head, separator, body = _split_head(stored)
    line_ending = "\r\n" if separator == "\r\n\r\n" else "\n"
    fields: list[str] = []  # with their continuation lines
    for line in head.split(line_ending):
        if fields and line[:1] in (" ", "\t"):
            fields[-1] += f"\n{line}"
        else:
            fields.append(line)
    if any(field.lower().startswith("content-transfer-encoding:") for field in fields):
        return stored
    ctype = next((f for f in fields if f.lower().startswith("content-type:")), "")
    # Let the MIME parser recognize complete delimiter lines and actual parts;
    # a line such as --bogus is not a delimiter for boundary="b".
    parsed = message_from_string(stored)
    if parsed.get_content_maintype() == "multipart" and parsed.is_multipart():
        return stored
    kept = [f for f in fields if not f.lower().startswith(_BODY_FORMAT_HEADERS)]
    declared = re.match(r"content-type:\s*text/(plain|html)\b", ctype, re.IGNORECASE)
    if declared and not markdown_body:
        subtype = declared[1].lower()
    else:
        subtype = "html" if _looks_like_html(body) else "plain"
    kept += [
        "MIME-Version: 1.0",
        f"Content-Type: text/{subtype}; charset=utf-8",
        "Content-Transfer-Encoding: 8bit",
    ]
    # The header block is rewritten with LF, so its blank line must match it.
    return "\n".join(kept) + "\n\n" + body


_LIST_ITEM = re.compile(r"(?P<indent>[ \t]*)(?:[-*+]|\d+\.)[ \t]+")
_FENCE = re.compile(r"[ \t]*(`{3,}|~{3,})(.*)$")


def widen_nested_lists(text: str) -> str:
    """Indent nested list items by 4 columns per level, as Python-Markdown needs.

    People and models write 2 or 3. The lines of an item move along with it.
    """
    result = []
    levels: list[tuple[int, int]] = []  # (column in text, column in result)
    fence = ""
    after_blank = True
    for line in text.split("\n"):
        columns = line.expandtabs(4)
        indent = len(columns) - len(columns.lstrip())
        shift = levels[-1][1] - levels[-1][0] if levels else 0
        marker = _FENCE.match(line)
        if fence:
            if marker and marker[1].startswith(fence) and not marker[2].strip():
                fence = ""
        elif marker:
            fence = marker[1]
            if not indent:
                levels = []
                shift = 0
        elif _LIST_ITEM.match(line) and (levels or indent < 4):
            while levels and indent < levels[-1][0] + 2:
                levels.pop()
            levels.append((indent, 4 * len(levels)))
            shift = levels[-1][1] - indent
        elif line.strip() and not indent and (after_blank or line.startswith("#")):
            levels = []
            shift = 0
        after_blank = not line.strip()
        if shift and indent and line.strip():
            line = " " * max(0, indent + shift) + columns.lstrip()
        result.append(line)
    return "\n".join(result)
