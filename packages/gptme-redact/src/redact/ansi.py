"""A view of text with terminal escape sequences removed, for detection.

Coloured output puts an SGR sequence, which ends in a letter, right against a
secret or in the middle of it, so no boundary or prefix matches. ``redact()``
scans this view as well as the original and maps the hits back.
"""

from __future__ import annotations

import re
from bisect import bisect_right
from collections.abc import Callable

# ESC, raw or as serialised in JSON and source (``\u001b``, ``\x1b``, ``\033``,
# ``\e``): agent transcripts carry both forms. Nested JSON doubles the backslash,
# so the whole run is taken, and only from its start so it is not rescanned.
_SLASHES = r"(?<!\\)\\++"
_ESC = rf"(?:\x1b|{_SLASHES}(?:u001[bB]|x1[bB]|033|e))"
_ANSI_RE = re.compile(
    _ESC + r"(?:"
    r"\[[0-?]*+[ -/]*+[@-~]"  # CSI
    r"|[()][A-Za-z0-9]|[=>78]"  # charset and keypad/cursor modes (``tput sgr0``)
    r")"
    r"|\x1b\][^\x07\x1b]*+(?:\x07|\x1b\\)"  # OSC (titles, hyperlinks)
    # OSC in serialised form, ended by a serialised BEL or ESC-backslash. The
    # body stops at any backslash, so an unterminated one is not rescanned.
    r"|" + _SLASHES + r"(?:u001[bB]|x1[bB]|033|e)\][^\x07\x1b\\\r\n]*+"
    r"(?:\x07|\\++(?:u0007|x07|007|a)|" + _ESC + r"\\++)"
)


def strip_ansi(
    text: str,
) -> tuple[str, Callable[[int, int], tuple[int, int]]] | None:
    """Return ``text`` without escape sequences and a span mapper back to it.

    Returns ``None`` when there is nothing to strip. The mapper takes a
    non-empty span of the stripped text and returns the original span, which
    includes any sequences inside it and none around it.
    """
    parts: list[str] = []
    stripped_starts: list[int] = []
    original_starts: list[int] = []
    cursor = length = 0
    for match in _ANSI_RE.finditer(text):
        if match.start() > cursor:
            parts.append(text[cursor : match.start()])
            stripped_starts.append(length)
            original_starts.append(cursor)
            length += match.start() - cursor
        cursor = match.end()
    if not cursor:
        return None
    parts.append(text[cursor:])
    stripped_starts.append(length)
    original_starts.append(cursor)

    def original(index: int) -> int:
        segment = bisect_right(stripped_starts, index) - 1
        return original_starts[segment] + index - stripped_starts[segment]

    def original_span(start: int, end: int) -> tuple[int, int]:
        return original(start), original(end - 1) + 1

    return "".join(parts), original_span
