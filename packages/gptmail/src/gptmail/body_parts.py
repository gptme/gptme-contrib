"""Which MIME leaf parts are a message's own body text (gptme/gptme-contrib#3090)."""

from __future__ import annotations

from email.message import Message


def is_attached(part: Message) -> bool:
    """An attachment, not body text: disposed ``attachment``, or a named file."""
    disposition = (part.get("Content-Disposition") or "").split(";")[0].strip()
    return disposition.lower() == "attachment" or part.get_filename() is not None


def body_parts(msg: Message) -> list[Message]:
    """The message's own body leaves, in MIME order.

    Inline text parts are all kept (Apple Mail splits a body around an inline
    image), ``multipart/alternative`` contributes one rendering (plain
    preferred), and attachments and embedded ``message/rfc822`` messages are
    never body: a forwarded message or a ``.txt`` log is not what the sender
    wrote (gptme/gptme-contrib#3090).
    """
    ctype = msg.get_content_type()
    if ctype == "message/rfc822" or is_attached(msg):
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
                if any(part.get_content_type() == "text/plain" for part in parts):
                    return parts
            return next((parts for parts in children if parts), [])
        return [part for parts in children for part in parts]
    if ctype in ("text/plain", "text/html"):
        return [msg]
    return []
