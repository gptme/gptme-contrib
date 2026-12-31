"""Which MIME leaf parts are a message's own body text (gptme/gptme-contrib#3090)."""

from __future__ import annotations

from email.message import Message


def is_attached(part: Message) -> bool:
    """An attachment, not body text: disposed ``attachment``, or a named file."""
    disposition = (part.get("Content-Disposition") or "").split(";")[0].strip()
    return disposition.lower() == "attachment" or part.get_filename() is not None


def carries_more_than_text(msg: Message) -> bool:
    """Whether a message holds anything besides plain/HTML renderings of its text.

    True for attachments, inline images, embedded messages and other non-text
    leaves. The ``multipart/alternative`` copy of a Markdown send (plain plus
    HTML) is not one.
    """
    for part in msg.walk():
        ctype = part.get_content_type()
        if ctype.startswith("message/") or is_attached(part):
            return True
        if part.is_multipart():
            continue
        if ctype not in ("text/plain", "text/html"):
            return True
    return False


def _has_text(part: Message) -> bool:
    payload = part.get_payload(decode=True)
    if not isinstance(payload, bytes):
        return False
    try:
        text = payload.decode(part.get_content_charset() or "utf-8", "replace")
    except LookupError:  # a charset Python doesn't know
        text = payload.decode("utf-8", "replace")
    return bool(text.strip())


def body_parts(msg: Message) -> list[Message]:
    """The message's own body leaves, in MIME order.

    Inline text parts are all kept (Apple Mail splits a body around an inline
    image), ``multipart/alternative`` contributes one rendering (plain
    preferred, unless it is blank), and attachments and embedded ``message/rfc822`` messages are
    never body: a forwarded message or a ``.txt`` log is not what the sender
    wrote (gptme/gptme-contrib#3090).
    """
    ctype = msg.get_content_type()
    if ctype in ("message/rfc822", "message/global") or is_attached(msg):
        return []
    if msg.is_multipart():
        payload = msg.get_payload()
        messages = [
            child
            for child in (payload if isinstance(payload, list) else [])
            if isinstance(child, Message)
        ]
        if ctype == "multipart/related":
            # Related resources are not additive body parts. RFC 2387 defaults
            # to the first child when no matching start Content-ID is supplied.
            start = msg.get_param("start")
            root = next(
                (child for child in messages if start and child.get("Content-ID") == start),
                messages[0] if messages else None,
            )
            return body_parts(root) if root is not None else []
        children = [body_parts(child) for child in messages]
        if ctype == "multipart/alternative":
            for parts in children:
                if any(
                    part.get_content_type() == "text/plain" and _has_text(part) for part in parts
                ):
                    return parts
            # Some senders leave the plain rendering blank and write only HTML.
            for parts in children:
                if any(_has_text(part) for part in parts):
                    return parts
            return next((parts for parts in children if parts), [])
        return [part for parts in children for part in parts]
    if ctype in ("text/plain", "text/html"):
        return [msg]
    return []


def mime_digest(msg: Message) -> str:
    """Fingerprint MIME content independently of transport Message-ID.

    Storage contains only the selected body, so preserve a local digest of all
    MIME content to distinguish deliveries with different attachments. Boundary
    strings and transfer encodings are transport details, not content.
    """
    import hashlib
    import json

    def content(part: Message) -> object:
        metadata = (
            part.get_content_type(),
            part.get_content_charset(),
            part.get_filename(),
            part.get_content_disposition(),
            part.get("Content-ID"),
            part.get_param("start"),
        )
        payload = part.get_payload()
        if isinstance(payload, list):
            if part.get_content_type() in ("message/rfc822", "message/global"):
                return metadata, [
                    embedded(child) for child in payload if isinstance(child, Message)
                ]
            return metadata, [content(child) for child in payload if isinstance(child, Message)]
        decoded = part.get_payload(decode=True)
        return metadata, decoded.hex() if isinstance(decoded, bytes) else str(payload or "")

    def embedded(message: Message) -> object:
        try:
            return message.as_string()
        except (LookupError, UnicodeError):  # a charset Python doesn't know
            return [[k, str(v)] for k, v in message.raw_items()], content(message)

    # Plain/HTML text can be compared on its stored body. A single-part file
    # cannot: storage keeps only a note, not the payload (even equal-size files
    # can differ). Give it the same content-based protection as multipart mail.
    if not msg.is_multipart() and not carries_more_than_text(msg):
        return ""
    return hashlib.sha256(json.dumps(content(msg), ensure_ascii=True).encode()).hexdigest()
