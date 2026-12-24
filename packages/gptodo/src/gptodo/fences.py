"""Find fenced code blocks in a task body: the one fence scanner gptodo uses.

The done gate (``count_subtasks``), ``--set-subtask``, the skipped-item check
and the recurring reset (``untick_checklist``) must agree on which lines are
code, or a checkbox one of them treats as live is invisible to another
(gptme/gptme-contrib#3842). A fence ends at a matching delimiter, and also when
the list item or blockquote that holds it ends, as CommonMark renders it.
"""

from __future__ import annotations

import re

QUOTE_RE = re.compile(r"^([ \t]*>[ \t]?)+")
# A blockquote may open inside a list item on the marker line (`- > ```...`).
_FENCE_RE = re.compile(
    r"^[ \t]*(?:(?:[-*+]|[0-9]+[.)])[ \t]+(?P<quotes>(?:>[ \t]?)*))?(?P<fence>`{3,}|~{3,})"
)
_LIST_RE = re.compile(r"^[ \t]*(?:[-*+]|[0-9]+[.)])[ \t]+")


def _columns(text: str, prefix: str) -> int:
    """Measure Markdown indentation with four-column tabs at the source offset."""
    return len((prefix + text).expandtabs(4)) - len(prefix.expandtabs(4))


def fence_mask(lines: list[str]) -> list[bool]:
    """Whether each line is fenced code, its opening and closing delimiters included."""
    mask = []
    fence = ""
    fence_quotes = 0
    quote_list_boundary: tuple[int, int] | None = None
    list_indent = 0
    list_containers: list[tuple[int, int]] = []
    for line in lines:
        # Remove quote containers for parsing only.
        quote = QUOTE_RE.match(line)
        prefix = quote.group() if quote else ""
        candidate = line[len(prefix) :]
        quote_depth = prefix.count(">")
        if fence and quote_depth >= fence_quotes:
            # Inside code, additional '>' characters are literal content, not
            # new quote containers (and must not turn into closing fences).
            container = re.match(rf"^(?:[ \t]*>[ \t]?){{{fence_quotes}}}", line)
            assert container is not None
            candidate = line[container.end() :]
        outside_quote_list = False
        if fence and quote_list_boundary:
            outer_depth, required_indent = quote_list_boundary
            outer = re.match(rf"^(?:[ \t]*>[ \t]?){{{outer_depth}}}", line)
            if outer is not None:
                remainder = line[outer.end() :]
                padding = remainder[: len(remainder) - len(remainder.lstrip(" \t"))]
                outside_quote_list = bool(remainder.strip()) and (
                    _columns(padding, outer.group()) < required_indent
                )
        source_prefix = line[: len(line) - len(candidate)]
        whitespace = candidate[: len(candidate) - len(candidate.lstrip(" \t"))]
        indent = _columns(whitespace, source_prefix)
        if fence and (
            quote_depth < fence_quotes
            or outside_quote_list
            or (candidate.strip() and indent < list_indent)
        ):
            # A container can end a fence without an explicit delimiter. Parse
            # this same line again outside the fence so later work reopens.
            fence = ""
            candidate = line[len(prefix) :]
            whitespace = candidate[: len(candidate) - len(candidate.lstrip(" \t"))]
            indent = _columns(whitespace, prefix)
        if not fence:
            # List context survives blank lines and also owns fences opened on
            # continuation lines, rather than directly after a list marker.
            while list_containers and (
                quote_depth != list_containers[-1][0]
                or (candidate.strip() and indent < list_containers[-1][1])
            ):
                list_containers.pop()
            # Fence indentation is relative to the enclosing container, not
            # the new list marker (if any) on this line. Four extra columns
            # denote indented code, not a fence delimiter.
            container_indent = list_containers[-1][1] if list_containers else 0
            if item := _LIST_RE.match(candidate):
                list_containers.append((quote_depth, _columns(item.group(), prefix)))
        if fence:
            # Only a matching delimiter of at least the opening length closes
            # a fence; inner examples and info strings are not closing fences.
            if indent - list_indent <= 3 and re.fullmatch(
                rf"[ \t]*{re.escape(fence[0])}{{{len(fence)},}}\s*", candidate
            ):
                fence = ""
            mask.append(True)
        elif (
            (opening := _FENCE_RE.match(candidate))
            and indent - container_indent <= 3
            and not (opening["fence"].startswith("`") and "`" in candidate[opening.end() :])
        ):
            # Backtick fence info strings cannot contain backticks: a line
            # like ```example``` is an inline code span, not a fence opener.
            fence = opening["fence"]
            # Quotes nested in the list item own the fence: continuation lines
            # carry them as a prefix, and indentation restarts inside them.
            nested_quotes = (opening["quotes"] or "").count(">")
            # Keep the list boundary outside the nested quote as well as the
            # indentation inside it; a dedented quote starts a new block.
            quote_list_boundary = list_containers[-1] if nested_quotes else None
            fence_quotes = quote_depth + nested_quotes
            list_indent = list_containers[-1][1] if list_containers and not nested_quotes else 0
            mask.append(True)
        else:
            mask.append(False)
    return mask


def unfenced_lines(lines: list[str]) -> list[tuple[int, str]]:
    """``(index, text)`` of each line outside fenced code, indent and quote removed."""
    return [
        (index, re.sub(r"^\s*(?:>\s*)?", "", line))
        for index, (line, code) in enumerate(zip(lines, fence_mask(lines)))
        if not code
    ]
