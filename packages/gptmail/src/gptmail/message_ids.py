"""Read message IDs from mail headers."""

import re


def header_message_ids(value: str) -> set[str]:
    """Message IDs in a header value, without brackets or (comments)."""
    if "<" not in value:
        return {value} if value else set()
    ids: set[str] = set()
    depth = 0
    for token in re.findall(r"\\.|<[^<>]+>|[()]", value):
        if token == "(":
            depth += 1
        elif token == ")":
            depth = max(0, depth - 1)
        elif token[0] == "<" and depth == 0:
            ids.add(token[1:-1])
    return ids


def bare_message_id(message_id: str) -> str:
    """A message's own ID without brackets or the comment around it.

    The sender chose the value, so it can name another message as well, as
    in ``x <other@example.com>``. It is one ID all the same.
    """
    first = re.match(r"\s*(?:\([^()<>]*\)\s*)?<([^<>]+)>", message_id)
    return first[1] if first else re.sub(r"[<>]", "", message_id).strip()
