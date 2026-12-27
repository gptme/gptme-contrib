"""Read gptme's XML tool calls, with their content as the model wrote it.

The ``<tool-use>`` rules follow ``gptme/tools/_xml_calls.py``: which text is a
call, where it ends, and which entities in it are escapes. gptme before
gptme/gptme#7488 read calls with an HTML parser, which dropped tags from unescaped
content; for those sessions this returns what was written, not what was run.
"""

from __future__ import annotations

import re
from collections.abc import Collection, Iterator, Sequence
from html import unescape
from typing import NamedTuple

_ATTRS = r"""((?:\s+[\w-]+\s*=\s*(?:"[^"]*"|'[^']*'))*)\s*"""
_ATTR_VALUE = re.compile(r"""=\s*(?:"([^"]*)"|'([^']*)')""")

# What can start a block at the top level of a message. Calls in a comment or in
# a CDATA section are text.
_BLOCK = re.compile(
    r"<!--.*?-->|<!\[CDATA\[.*?\]\]>|(?P<tool_use><tool-use>)"
    # Another opening tag before the first <invoke>: prose only mentions this one.
    r"|<function_calls>(?P<invokes>(?:(?!<invoke\s|<function_calls>|<tool-use>).)*<invoke\s.*?)"
    r"</function_calls>",
    re.DOTALL,
)
# A CDATA section may hold a closing tag, so it is skipped as a whole.
_TOOL_USE_END = re.compile(r"<!\[CDATA\[.*?\]\]>|(?P<end></tool-use>)", re.DOTALL)
_OPEN_TAG = re.compile(r"\s*(?P<tag><([A-Za-z][\w.-]*)" + _ATTRS + r"(/?)>)")
_CDATA = re.compile(r"<!\[CDATA\[((?:(?!\]\]>).)*)\]\]>", re.DOTALL)
# What gptme and models escape in a call. Others, like &nbsp;, are content.
_ESCAPED = re.compile(r"&(?:amp|lt|gt|quot|apos|#\d+|#[xX][0-9a-fA-F]+);")

_INVOKE = re.compile(r'<invoke\s+name="([\w-]+)"' + _ATTRS + r">(.*?)</invoke>", re.DOTALL)
_PARAM = re.compile(r"<(\w+)>(.*?)</\1>", re.DOTALL)


class XmlCall(NamedTuple):
    tool: str
    args: str  # attribute values, joined as gptme's own output joins them
    content: str
    params: dict[str, str]  # named parameters of an <invoke>
    start: int
    end: int


def _attr_values(attrs: str, entity: re.Pattern[str]) -> str:
    values = " ".join(a or b for a, b in _ATTR_VALUE.findall(attrs))
    return entity.sub(lambda m: unescape(m.group()), values)


def _content(body: str) -> str:
    body = body.strip()
    if cdata := _CDATA.fullmatch(body):
        return cdata[1].strip()
    # A closing tag can't occur in escaped content, so this was written as is, and
    # an &lt; in it is meant: a page that shows a code sample.
    if re.search(r"</[A-Za-z]", body):
        return body
    return _ESCAPED.sub(lambda m: unescape(m.group()), body).strip()


def _tool_use_calls(text: str, start: int, end: int) -> list[XmlCall]:
    """The calls in ``text[start:end]``, or none if it isn't a row of closed tags."""
    calls = []
    body = text[start:end]
    pos = 0
    while body[pos:].strip():
        tag = _OPEN_TAG.match(body, pos)
        if tag is None:
            return []
        _, name, attrs, empty = tag.groups()
        pos = tag.end()
        content = ""
        if not empty:
            # The content may hold the same closing tag: the call ends at the one
            # that another call or the end of the block follows.
            close = re.compile(rf"</{re.escape(name)}\s*>(?=\s*(?:<[A-Za-z]|$))").search(body, pos)
            if close is None:
                return []
            content = _content(body[pos : close.start()])
            pos = close.end()
        args = _attr_values(attrs, _ESCAPED)
        calls.append(XmlCall(name, args, content, {}, start + tag.start("tag"), start + pos))
    return calls


def _invoke_calls(text: str, start: int, end: int) -> list[XmlCall]:
    """The calls in a ``<function_calls>`` body, which gptme reads with an HTML parser."""
    calls = []
    for m in _INVOKE.finditer(text, start, end):
        # In an attribute, unlike in text, an HTML parser leaves ``&copy=2`` alone:
        # only entities that end in a semicolon count.
        args = _attr_values(m[2], re.compile(r"&#?\w+;"))
        body = m[3].strip()
        # With attributes, the body is the tool's content and may hold any tags.
        params = {} if args else {k: unescape(v.strip()) for k, v in _PARAM.findall(body)}
        calls.append(XmlCall(m[1], args, unescape(body), params, m.start(), m.end()))
    return calls


def iter_xml_calls(
    text: str, fences: Sequence[tuple[int, int]], known_tools: Collection[str]
) -> Iterator[XmlCall]:
    """The XML calls in ``text`` that don't start inside one of ``fences``.

    The first and last call of a block take in its wrapper tags, so that those do
    not become assistant prose.
    """
    last_end = text.rfind("</tool-use>")
    pos = 0
    while block := _BLOCK.search(text, pos):
        fence_end = next((e for s, e in fences if s <= block.start() < e), None)
        if fence_end is not None:
            pos = fence_end
            continue
        pos = block.end()
        if block["tool_use"]:
            if pos > last_end or not _OPEN_TAG.match(text, pos):
                continue
            ends = _TOOL_USE_END.finditer(text, pos)
            end = next((m for m in ends if m["end"]), None)
            if end is None:
                continue
            calls = _tool_use_calls(text, pos, end.start())
            if not calls:
                # A tag that prose only mentions must not hide the call after it.
                continue
            pos = end.end()
            # Models write <Shell> too, but an MCP tool may have capitals.
            calls = [
                c._replace(tool=c.tool.lower()) if c.tool.lower() in known_tools else c
                for c in calls
            ]
        elif block["invokes"]:
            calls = _invoke_calls(text, *block.span("invokes"))
        else:
            continue
        if calls:
            calls[0] = calls[0]._replace(start=block.start())
            calls[-1] = calls[-1]._replace(end=pos)
        yield from calls
