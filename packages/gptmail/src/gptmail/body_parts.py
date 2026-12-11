"""Which MIME leaf parts are a message's own body text (gptme/gptme-contrib#3090)."""

from __future__ import annotations

from email.message import Message


def is_attached(part: Message) -> bool:
    """An attachment, not body text: disposed ``attachment``, or a named file."""
    disposition = (part.get("Content-Disposition") or "").split(";")[0].strip()
    return disposition.lower() == "attachment" or part.get_filename() is not None


def body_parts(msg: Message) -> tuple[list[Message], list[Message]]:
    """``(plain, html)`` leaf parts that make up ``msg``'s own body, in order.

    Inline text parts are all kept (Apple Mail splits a body around an inline
    image), ``multipart/alternative`` contributes one rendering (plain
    preferred), and attachments and embedded ``message/rfc822`` messages are
    never body: a forwarded message or a ``.txt`` log is not what the sender
    wrote (gptme/gptme-contrib#3090).
    """
    ctype = msg.get_content_type()
    if ctype == "message/rfc822":
        return [], []
    if msg.is_multipart():
        payload = msg.get_payload()
        children = [
            body_parts(child)
            for child in (payload if isinstance(payload, list) else [])
            if isinstance(child, Message)
        ]
        if ctype == "multipart/alternative":
            for plain, _ in children:
                if plain:
                    return plain, []
            for _, html in children:
                if html:
                    return [], html
            return [], []
        return (
            [p for plain, _ in children for p in plain],
            [h for _, html in children for h in html],
        )
    if is_attached(msg):
        return [], []
    if ctype == "text/plain":
        return [msg], []
    if ctype == "text/html":
        return [], [msg]
    return [], []
